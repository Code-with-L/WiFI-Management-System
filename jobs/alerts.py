"""Operator alerts: one notification per issue, masked, rate limited.

Channels are Telegram (cheapest to run from Kenya, no SMTP setup) and email.
Whichever is configured wins; if neither is, the alert is logged as a warning so
a missing channel is visible in the worker log rather than silently dropped.

Two rules are enforced here rather than at each call site:

* nothing secret or identifying leaves the process. Phone numbers are masked and
  no amount, receipt or raw callback is ever included;
* an issue alerts at most once per cooldown window, so a fault that persists for
  a day does not produce a day of notifications.
"""

import logging

from django.conf import settings
from django.core.cache import cache
from django.core.mail import send_mail

from . import conf

log = logging.getLogger(__name__)

ALERT_PREFIX = "jobs:alert:"

# Alert kinds. The kind doubles as the rate-limit key, so one stale heartbeat
# cannot suppress an unrelated payment alert.
KIND_MANUAL_REVIEW = "manual_review"
KIND_HEARTBEAT_STALE = "heartbeat_stale"
KIND_RECONCILE_FAILING = "reconcile_failing"
KIND_PAYMENT_STUCK = "payment_stuck"

SENDER_EMAIL = getattr(settings, "DEFAULT_FROM_EMAIL", "hotspot@localhost")


def mask_phone(phone):
    """254712345678 -> 2547****678, so an alert cannot identify a customer.

    Short or unexpected values are masked more aggressively rather than being
    echoed back in full.
    """
    digits = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(digits) < 7:
        return "****"
    return f"{digits[:4]}****{digits[-3:]}"


def _cooldown_key(kind):
    return f"{ALERT_PREFIX}{kind}"


def alert_once(kind, subject, body):
    """Send an alert unless one of the same kind went out inside the cooldown.

    Returns True when a notification was sent, False when suppressed. Suppression
    is logged at debug so the worker log still shows the alert was considered.
    """
    key = _cooldown_key(kind)
    if not cache.add(key, "1", conf.ALERT_COOLDOWN_SECONDS):
        log.debug("alert suppressed kind=%s subject=%s", kind, subject)
        return False

    sent = _dispatch(subject, body)
    if not sent:
        # Do not burn the cooldown on an alert nobody received: without a
        # channel this must stay retryable, and a channel that is merely
        # misconfigured should not silence the issue for an hour.
        cache.delete(key)
    return sent


def _dispatch(subject, body):
    channels = []
    if conf.TELEGRAM_BOT_TOKEN and conf.TELEGRAM_CHAT_ID:
        channels.append("telegram")
    # ALERT_EMAIL_TO is the switch for email: leaving it empty means no address
    # to send to, whatever EMAIL_BACKEND happens to be set.
    if getattr(settings, "ALERT_EMAIL_TO", ""):
        channels.append("email")

    if not channels:
        log.warning("alert not sent, no channel configured: %s", subject)
        return False

    sent = False
    for channel in channels:
        try:
            if channel == "telegram":
                ok = _send_telegram(subject, body)
            else:
                ok = _send_email(subject, body)
            sent = sent or ok
        except Exception:  # noqa: BLE001 - an alert must never kill the task
            log.exception("alert channel failed channel=%s subject=%s", channel, subject)
    return sent


def _send_telegram(subject, body):
    """Post to the Bot API. Returns False on a non-2xx reply."""
    import requests

    url = f"https://api.telegram.org/bot{conf.TELEGRAM_BOT_TOKEN}/sendMessage"
    response = requests.post(
        url,
        json={"chat_id": conf.TELEGRAM_CHAT_ID, "text": f"*{subject}*\n{body}"},
        timeout=10,
    )
    if not response.ok:
        log.warning("telegram alert rejected status=%s", response.status_code)
        return False
    return True


def _send_email(subject, body):
    """Send the alert email, prefixed with the business name.

    "[Acme WiFi] Payment needs manual review" is routable when three shops share
    one server; a bare "Payment needs manual review" is not.
    """
    prefix = alert_prefix()
    sent = send_mail(
        subject=f"{prefix} {subject}" if prefix else subject,
        message=body,
        from_email=SENDER_EMAIL,
        recipient_list=[address for address in [settings.ALERT_EMAIL_TO] if address],
        fail_silently=False,
    )
    return bool(sent)


def alert_prefix():
    """The `[Business Name]` prefix, or "" when the name is unknown.

    Imported inside the function because `billing` imports `core`, and importing
    it at module scope would make `jobs` depend on the billing app's import order.
    A branding problem must never stop an alert going out.
    """
    try:
        from billing.conf import alert_prefix as _prefix

        return _prefix()
    except Exception:  # noqa: BLE001 - an alert is more important than a prefix
        log.warning("Could not read the business name for the alert subject.")
        return ""


def reset_alert_cooldown(kind):
    """Clear the cooldown for a kind. Used by the tests and after a fix."""
    cache.delete(_cooldown_key(kind))
