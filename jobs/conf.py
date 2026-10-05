"""Tunables for the background jobs, all overridable by environment variable.

Kept apart from tasks.py so the thresholds the alerts depend on are in one
readable place rather than scattered through the task bodies.
"""

import os


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name, default=False):
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


# --- task locking ------------------------------------------------------------
# A lock outlives the task it protects so a worker killed mid-run cannot wedge
# the schedule forever. Slightly longer than the longest task time limit.
LOCK_TTL_SECONDS = _env_int("JOBS_LOCK_TTL_SECONDS", 330)

# --- heartbeat ---------------------------------------------------------------
# healthcheck_heartbeat runs every minute; three missed minutes is the alarm.
HEARTBEAT_CACHE_KEY = "jobs:heartbeat"
HEARTBEAT_STALE_SECONDS = _env_int("JOBS_HEARTBEAT_STALE_SECONDS", 180)

# --- alerting ----------------------------------------------------------------
# One notification per issue per hour, so a persistent fault cannot flood.
ALERT_COOLDOWN_SECONDS = _env_int("JOBS_ALERT_COOLDOWN_SECONDS", 3600)
# Consecutive reconcile failures before an alert is raised.
RECONCILE_FAILURE_THRESHOLD = _env_int("JOBS_RECONCILE_FAILURE_THRESHOLD", 3)
# A pending payment older than this is worth a nudge.
STUCK_PAYMENT_SECONDS = _env_int("JOBS_STUCK_PAYMENT_SECONDS", 30 * 60)

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

# --- cleanup -----------------------------------------------------------------
RADPOSTAUTH_KEEP_DAYS = _env_int("JOBS_RADPOSTAUTH_KEEP_DAYS", 30)
ABANDONED_PAYMENT_DAYS = _env_int("JOBS_ABANDONED_PAYMENT_DAYS", 7)
ABANDONED_REASON = "abandoned"

# --- data retention ----------------------------------------------------------
# Kenya's Data Protection Act treats a phone number, MAC address and IP address as
# personal data that must not be kept longer than necessary. These windows
# decide how long each category is retained. They deliberately never apply to
# money: no Payment, Invoice or InvoiceItem row is ever deleted, and no money
# field is ever rewritten. See jobs/retention.py.
#
# 365 days keeps a full year of usage history, which is longer than most
# operators need for disputes but comfortably inside a defensible "necessary"
# window.
RETENTION_SESSIONS_DAYS = _env_int("RETENTION_SESSIONS_DAYS", 365)
# Raw Safaricom callbacks are the most sensitive thing stored: the payload
# contains the customer's MSISDN. Only the amount and receipt are kept, because
# those are what reconciliation needs.
RETENTION_RAW_CALLBACK_DAYS = _env_int("RETENTION_RAW_CALLBACK_DAYS", 90)
# Rows handled per statement, so a large backlog does not become one long
# transaction.
RETENTION_BATCH_SIZE = _env_int("RETENTION_BATCH_SIZE", 500)

# --- dashboard ---------------------------------------------------------------
# Pending payments older than this show on the System health panel.
DASHBOARD_STUCK_PAYMENT_SECONDS = _env_int("JOBS_DASHBOARD_STUCK_PAYMENT_SECONDS", 10 * 60)

# Celery runs tasks eagerly (in-process) when this is on. Used by the test suite
# and handy for a single-process deployment with no worker.
ALWAYS_EAGER = _env_bool("CELERY_TASK_ALWAYS_EAGER", False)

# Set false in tests that assert on lock behaviour, so the scheduler cannot
# serialise the cases that need two concurrent runs.
DISABLE_LOCKS = _env_bool("JOBS_DISABLE_LOCKS", False)
