"""Runtime configuration, read from environment variables only.

No secret is ever stored in code or logged. The only required variable for
Django is RADIUS_SHARED_SECRET (used for Disconnect-Requests); it is read
lazily so management commands that do not need it still work.
"""
import os

from django.core.exceptions import ImproperlyConfigured


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must be an integer") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw in (None, ""):
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def coa_secret() -> bytes:
    """Shared secret used for RFC 5176 Disconnect-Requests (same as the NAS secret)."""
    secret = os.environ.get("RADIUS_COA_SECRET") or os.environ.get("RADIUS_SHARED_SECRET")
    if not secret:
        raise ImproperlyConfigured("RADIUS_SHARED_SECRET (or RADIUS_COA_SECRET) is not set")
    return secret.encode("utf-8")


# Behaviour toggles ---------------------------------------------------------
AUTOSYNC = _env_bool("RADIUS_AUTOSYNC", True)
RESYNC_ON_PACKAGE_SAVE = _env_bool("RADIUS_RESYNC_ON_PACKAGE_SAVE", True)

# RADIUS reply values -------------------------------------------------------
INTERIM_INTERVAL = _env_int("RADIUS_INTERIM_INTERVAL", 60)            # seconds
IDLE_TIMEOUT = _env_int("RADIUS_IDLE_TIMEOUT", 600)                   # seconds
MAX_SESSION_SECONDS = _env_int("RADIUS_MAX_SESSION_SECONDS", 7 * 86400)
STALE_AFTER_SECONDS = _env_int("RADIUS_STALE_AFTER_SECONDS", 600)

# Disconnect-Request (CoA/PoD) ----------------------------------------------
COA_PORT = _env_int("RADIUS_COA_PORT", 3799)
COA_TIMEOUT = _env_int("RADIUS_COA_TIMEOUT", 2)
COA_RETRIES = _env_int("RADIUS_COA_RETRIES", 1)
COA_HOST_OVERRIDE = os.environ.get("RADIUS_COA_HOST_OVERRIDE", "")  # e.g. 10.66.0.2

# Postgres advisory lock keys (serialise writers) ---------------------------
SYNC_LOCK_KEY = 7243001
INGEST_LOCK_KEY = 7243002
