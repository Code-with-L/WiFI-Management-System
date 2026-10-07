"""SECURITY: accounts, admin surface and the noisy diagnostics left on.

The checks here are about who can get in, not about whether the shop works. Two
of them are deliberately WARN rather than FAIL, because the answer depends on a
policy decision only the operator can make: how many superusers should exist, and
whether Telegram is wanted yet.
"""

from __future__ import annotations

from .base import check, fail, pass_, warn

#: The cashier and manager roles, as the project itself defines them. Imported
#: from billing.permissions at check time rather than restated here: an earlier version
#: of this check guessed at the permissions and reported a healthy install as
#: broken, because the real roles are billing roles (invoices and products), not
#: the voucher and payment permissions a hotspot check might assume.
EXPECTED_GROUPS = ("Cashier", "Manager")


@check("security")
def admin_url_is_default(ctx):
    """A default /admin/ is a free hint to whoever is scanning for logins.

    Not a FAIL on its own: renaming the URL hides nothing from a determined
    attacker and costs the operator muscle memory. Worth doing, not worth
    failing a deployment over.
    """
    try:
        from django.urls import resolve

        match = resolve("/admin/")
        is_default = getattr(match, "url_name", None) == "index"
    except Exception:  # noqa: BLE001
        return warn(
            "admin_url_is_default",
            "security",
            "Could not resolve /admin/ to see whether the admin URL was moved.",
            "Open /admin/ in a browser and confirm it loads.",
        )
    if is_default:
        return warn(
            "admin_url_is_default",
            "security",
            "The admin is still at /admin/, which every internet scanner already "
            "tries. Only staff who should not see it will stop.",
            "This install does not support moving the admin URL, so protect it "
            "instead: keep strong unique passwords, limit it to staff, and put "
            "it behind an IP allowlist or a second factor. A hidden path is not "
            "access control.",
        )
    return pass_(
        "admin_url_is_default", "security", "The admin is not at the default /admin/."
    )


@check("security")
def superuser_count(ctx):
    from django.contrib.auth.models import User

    count = User.objects.filter(is_superuser=True, is_active=True).count()
    if count == 0:
        return fail(
            "superuser_count",
            "security",
            "There is no active superuser, so nobody can reach the admin to fix "
            "anything.",
            "Create one: python manage.py createsuperuser",
        )
    if count > 2:
        return warn(
            "superuser_count",
            "security",
            f"{count} active superusers. Every one of them is a full bypass of "
            "every permission in the app, and every one is a login someone has "
            "to remember to disable when they leave.",
            "Review who needs full access at "
            "/admin/auth/user/, and demote anyone who does not to a Manager with "
            "a group instead. Keep at least one superuser as a break-glass "
            "account.",
            count=count,
        )
    return pass_(
        "superuser_count",
        "security",
        f"{count} active superuser account(s).",
        count=count,
    )


@check("security")
def password_validators_configured(ctx):
    """Django does nothing about weak passwords unless validators are configured.

    Empty AUTH_PASSWORD_VALIDATORS means a staff member can set their password
    to 'a', and Django will accept it without complaint.
    """
    validators = list(ctx.setting("AUTH_PASSWORD_VALIDATORS", []) or [])
    classes = {
        entry.get("NAME", "").rsplit(".", 1)[-1]
        for entry in validators
        if hasattr(entry, "get")
    }
    if not validators:
        return fail(
            "password_validators_configured",
            "security",
            "No password validators are configured, so any password can be set "
            "for a staff or manager account, including an empty one.",
            "Add the minimum-length and common-password validators to "
            "AUTH_PASSWORD_VALIDATORS in hotspot/settings.py, then have staff "
            "change their passwords.",
        )
    missing = []
    if "MinimumLengthValidator" not in classes:
        missing.append("a minimum length")
    if "CommonPasswordValidator" not in classes:
        missing.append("a common-password blocklist")
    if missing:
        return warn(
            "password_validators_configured",
            "security",
            "Password validators are configured but missing " + " and ".join(missing)
            + ".",
            "Add MinimumLengthValidator and CommonPasswordValidator to "
            "AUTH_PASSWORD_VALIDATORS in hotspot/settings.py.",
            validators=sorted(classes),
        )
    return pass_(
        "password_validators_configured",
        "security",
        "Password validators are configured, including minimum length and a "
        "common-password blocklist.",
        validators=sorted(classes),
    )


@check("security")
def staff_passwords_usable(ctx):
    """Staff accounts with an unusable password cannot log in at all.

    Also reports, plainly, the one thing this cannot check: whether an existing
    password meets today's policy. Django never re-validates a password that was
    set earlier, and testing strength would mean guessing candidates against a
    hash, which is not something a health check should do.
    """
    from django.contrib.auth.models import User

    staff = User.objects.filter(is_staff=True, is_active=True)
    unusable = [
        user.username for user in staff.iterator(chunk_size=200)
        if not user.has_usable_password()
    ]
    if unusable:
        return fail(
            "staff_passwords_usable",
            "security",
            f"{len(unusable)} active staff account(s) cannot log in because no "
            "usable password is set: " + ", ".join(unusable[:5])
            + ("; and others" if len(unusable) > 5 else "") + ".",
            "Set passwords for them at /admin/auth/user/, or have each person use "
            "the 'forgot password' link on the login page.",
            affected=unusable[:20],
        )
    return pass_(
        "staff_passwords_usable",
        "security",
        f"All {staff.count()} active staff account(s) have a usable password. "
        "Whether those passwords meet today's policy cannot be checked without "
        "guessing candidates against the hash, so ask staff to rotate them if "
        "the policy has tightened recently.",
        staff=staff.count(),
    )


@check("security")
def staff_groups_exist(ctx):
    """The two access groups exist and still hold the permissions they define.

    billing's post_migrate hook grants them, so a group that has lost permissions
    means someone edited it by hand or a restore came from an older schema. The
    expectation is read from billing.permissions, which is where the grant itself comes
    from, so the two cannot drift apart.
    """
    from django.contrib.auth.models import Group, Permission

    try:
        from billing import permissions as billing_roles
    except Exception as exc:  # noqa: BLE001
        return fail(
            "staff_groups_exist",
            "security",
            f"Could not read the role definitions from billing.conf: "
            f"{type(exc).__name__}.",
            "Run `python manage.py check` and fix the import error it reports.",
        )

    expected = {
        billing_roles.CASHIER_GROUP: tuple(billing_roles.CASHIER_PERMISSIONS),
        billing_roles.MANAGER_GROUP: tuple(billing_roles.MANAGER_PERMISSIONS),
    }
    missing, thin = [], []
    for group_name in EXPECTED_GROUPS:
        if not Group.objects.filter(name=group_name).exists():
            missing.append(group_name)
    for group_name, required in expected.items():
        group = Group.objects.filter(name=group_name).first()
        if not group:
            continue
        # billing/permissions.py lists bare codenames, and billing's post_migrate
        # grant matches them on app_label="billing" too, so both sides key on the
        # (app, codename) pair rather than the codename alone.
        have = {
            (app, codename)
            for app, codename in Permission.objects.filter(group=group).values_list(
                "content_type__app_label", "codename"
            )
        }
        absent = [
            codename for codename in required
            if ("billing", codename) not in have
        ]
        if absent:
            thin.append(f"{group_name} is missing {', '.join(absent)}")
    if missing:
        return fail(
            "staff_groups_exist",
            "security",
            "These access groups do not exist: " + ", ".join(missing)
            + ". Staff cannot be given role-scoped permissions, so they either "
            "get none or get a superuser's full access.",
            "Create them by running the post_migrate grant: "
            "`python manage.py migrate billing`, or set the permissions by hand at "
            "/admin/auth/group/. The role definitions are in billing/permissions.py.",
            missing=missing,
        )
    if thin:
        return warn(
            "staff_groups_exist",
            "security",
            "The groups exist but have lost permissions: " + "; ".join(thin) + ".",
            "Re-run `python manage.py migrate billing` to restore them from "
            "billing/permissions.py, or edit each group at /admin/auth/group/. A cashier "
            "who cannot see vouchers cannot sell one.",
            thin=len(thin),
        )
    return pass_(
        "staff_groups_exist",
        "security",
        "Cashier and Manager both exist and hold every permission the project's "
        "own role definitions give them.",
    )


@check("security")
def client_ip_debug_off(ctx):
    """The client-IP diagnostic exposes the request path and peer of every call.

    It is useful for an hour while setting up a proxy and wrong for a production
    install, because it tells anyone who reaches /healthz what the proxy chain
    looks like from the inside.
    """
    if ctx.setting("CLIENT_IP_DEBUG", False):
        return warn(
            "client_ip_debug_off",
            "security",
            "DJANGO_CLIENT_IP_DEBUG is on, so /healthz reports the peer and "
            "resolved client address of every request to anyone who can reach it.",
            "Set DJANGO_CLIENT_IP_DEBUG=false in .env and restart web. Turn it on "
            "again only while you are debugging the proxy, and turn it off "
            "afterwards.",
        )
    return pass_(
        "client_ip_debug_off",
        "security",
        "The client-IP diagnostic is off, so /healthz does not describe the "
        "proxy chain to the public.",
    )


@check("security")
def telegram_configured(ctx):
    """Telegram is optional, so not having it is a WARN and not a FAIL.

    The alerts are how a shop finds out that a reconcile job is failing or that
    a payment needs review. Without them, nothing surfaces until a customer
    complains.
    """
    token = (ctx.env("TELEGRAM_BOT_TOKEN", "") or "").strip()
    chat = (ctx.env("TELEGRAM_CHAT_ID", "") or "").strip()
    if not token and not chat:
        return warn(
            "telegram_configured",
            "security",
            "Telegram is not configured, so nothing tells you that a background "
            "job is failing or a payment needs review. You will find out when a "
            "customer complains.",
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in .env, then verify it "
            "delivers: `docker compose exec web python manage.py doctor "
            "--send-test-alert`. Leave it off if you prefer email or another "
            "channel.",
        )
    if not token or not chat:
        missing = "TELEGRAM_BOT_TOKEN" if not token else "TELEGRAM_CHAT_ID"
        return fail(
            "telegram_configured",
            "security",
            f"Telegram is half configured: {missing} is not set, so alerts will "
            "fail to send.",
            f"Set {missing} in .env, restart the worker, then run "
            "`docker compose exec web python manage.py doctor --send-test-alert`.",
        )
    return pass_(
        "telegram_configured",
        "security",
        "Telegram is configured for alerts (bot token and chat id both set).",
    )


def send_test_alert(ctx) -> tuple[bool, str]:
    """Send one test alert, bypassing the per-kind alert cooldown.

    Uses the dispatch path directly rather than `alert_once`, because a test
    alert that is swallowed by a cooldown is indistinguishable from one that
    failed to send. Never prints the token or the chat id.
    """
    from jobs import alerts

    token = (ctx.env("TELEGRAM_BOT_TOKEN", "") or "").strip()
    chat = (ctx.env("TELEGRAM_CHAT_ID", "") or "").strip()
    if not token or not chat:
        return False, (
            "Telegram is not configured (TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID "
            "is not set), so no test alert was sent."
        )
    try:
        alerts._dispatch(
            "Doctor test alert",
            "This is a test alert from `manage.py doctor --send-test-alert`. "
            "If you are reading it, alerts are working.",
        )
    except Exception as exc:  # noqa: BLE001
        return False, (
            f"The test alert could not be sent: {type(exc).__name__}. The bot "
            "token may be wrong, or this server may not be able to reach "
            "api.telegram.org."
        )
    return True, "A test alert was sent. Check your Telegram chat for it."
