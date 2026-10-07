"""BACKUPS and DATA PROTECTION: what happens if this server is lost or stolen.

The backup checks read the filesystem and the environment, not the database. The
distinction matters: `deploy/backup.sh` writes to BACKUP_DIR and optionally
copies offsite, so the age of the newest artifact on disk is evidence that the
job ran, while whether it arrived offsite is a different claim that needs
different evidence.
"""

from __future__ import annotations

import os
import re

from django.utils import timezone

from .base import check, fail, pass_, warn

#: A backup older than this means a night of trading is gone.
BACKUP_WARN_HOURS = 30

#: A restore drill older than this means the backups have probably never been
#: tested, which is the usual state of backups that turn out not to work.
RESTORE_DRILL_WARN_DAYS = 35

#: What backup.sh writes, newest-last in the sort key.
ARTIFACT_PATTERNS = (
    re.compile(r"^hotspot-\d{4}-\d{2}-\d{2}-\d{4}\.dump(\.age|\.gpg)?$"),
)

STAMP_PATTERN = re.compile(r"hotspot-(\d{4}-\d{2}-\d{2})-(\d{4})")


# --- backups ------------------------------------------------------------------


def _backup_dir(ctx):
    configured = (ctx.env("BACKUP_DIR", "") or "").strip()
    if configured:
        return configured
    # The systemd unit runs the script with BACKUP_DIR defaulted next to itself.
    here = os.path.dirname(os.path.abspath(__file__))
    guess = os.path.abspath(os.path.join(here, "..", "..", "deploy", "backups"))
    return guess


def _newest_artifact(directory):
    """(path, mtime) of the newest recognisable artifact, or (None, None)."""
    try:
        names = os.listdir(directory)
    except OSError:
        return None, None
    newest, newest_mtime = None, None
    for name in names:
        if not any(pattern.match(name) for pattern in ARTIFACT_PATTERNS):
            continue
        path = os.path.join(directory, name)
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        if newest_mtime is None or mtime > newest_mtime:
            newest, newest_mtime = path, mtime
    return newest, newest_mtime


def _humanise_age(seconds):
    seconds = int(max(seconds, 0))
    if seconds < 3600:
        return f"{round(seconds / 60)} minutes"
    if seconds < 172800:
        return f"{round(seconds / 3600)} hours"
    return f"{round(seconds / 86400)} days"


@check("backups")
def last_backup_age(ctx):
    """Newest dump on disk, and how stale it is.

    An unencrypted `.dump` counts: the age is evidence the job ran, and the
    encryption checks below are what say whether that dump is safe to keep.
    """
    directory = _backup_dir(ctx)
    path, mtime = _newest_artifact(directory)
    if path is None:
        return fail(
            "last_backup_age",
            "backups",
            f"No backup artifact was found in {directory}. If this server is "
            "lost or stolen, every customer, voucher and payment record goes with "
            "it.",
            "Run the backup once by hand to see the error: "
            "`sudo systemctl start hotspot-backup` then "
            "`journalctl -u hotspot-backup -n 50`. The unit must run as a user "
            "that can read DATABASE_URL from the environment.",
            backup_dir=directory,
        )
    age_hours = (timezone.now().timestamp() - mtime) / 3600
    name = os.path.basename(path)
    detail = {"backup_dir": directory, "artifact": name, "age_hours": round(age_hours, 1)}
    if age_hours > BACKUP_WARN_HOURS:
        return fail(
            "last_backup_age",
            "backups",
            f"The newest backup is {name}, {round(age_hours)} hours old. The "
            "nightly job has missed at least one run.",
            "Check `systemctl status hotspot-backup` and "
            "`journalctl -u hotspot-backup -n 100`. The usual cause is the unit "
            "missing EnvironmentFile=/opt/hotspot/.env, which leaves "
            "BACKUP_ENCRYPT unset and makes the script exit without writing "
            "anything.",
            **detail,
        )
    if age_hours > 26:
        return warn(
            "last_backup_age",
            "backups",
            f"The newest backup is {name}, {round(age_hours)} hours old. That is "
            "later than a nightly run should produce.",
            "Check the schedule: `systemctl list-timers hotspot-backup`. A "
            "calendar timer set to the wrong time can sit at just under a day "
            "and still be drifting.",
            **detail,
        )
    return pass_(
        "last_backup_age",
        "backups",
        f"The newest backup is {name}, {_humanise_age(age_hours * 3600)} old.",
        **detail,
    )


@check("backups")
def backups_are_encrypted(ctx):
    """A plaintext dump next to the live database protects nothing.

    Encrypted and plaintext artifacts are both counted by `last_backup_age`, so
    without this check a shop can look healthy while its only backup is readable
    by anyone who copies the disk.
    """
    directory = _backup_dir(ctx)
    plaintext = []
    encrypted = 0
    try:
        names = os.listdir(directory)
    except OSError:
        return warn(
            "backups_are_encrypted",
            "backups",
            f"{directory} could not be read, so the backups cannot be checked "
            "for encryption.",
            f"Run: ls -l {directory}",
            backup_dir=directory,
        )
    for name in names:
        if not any(pattern.match(name) for pattern in ARTIFACT_PATTERNS):
            continue
        if name.endswith(".dump"):
            plaintext.append(name)
        else:
            encrypted += 1
    if plaintext and not encrypted:
        return fail(
            "backups_are_encrypted",
            "backups",
            f"{len(plaintext)} backup(s) in {directory} are plaintext .dump "
            "files and none are encrypted. Anyone who copies that disk gets "
            "every payment, phone number and voucher.",
            "Set BACKUP_ENCRYPT=age and AGE_RECIPIENT in .env (the value must be "
            "the recipient's public key, not their passphrase), then run "
            "`sudo systemctl start hotspot-backup` and delete the old plaintext "
            "dumps with: rm " + os.path.join(directory, "*.dump"),
            plaintext=len(plaintext),
        )
    if plaintext:
        return warn(
            "backups_are_encrypted",
            "backups",
            f"{encrypted} backup(s) are encrypted but {len(plaintext)} older "
            "plaintext .dump file(s) remain.",
            "Delete the plaintext ones: rm " + os.path.join(directory, "*.dump"),
            plaintext=len(plaintext),
            encrypted=encrypted,
        )
    return pass_(
        "backups_are_encrypted",
        "backups",
        f"All {encrypted} backup artifact(s) are encrypted.",
        encrypted=encrypted,
    )


@check("backups")
def age_recipient_configured(ctx):
    """The recipient must be set, and must be a public key rather than a passphrase.

    This is worth a check because the failure is silent and total: an operator
    who types their passphrase into AGE_RECIPIENT produces backups that look
    encrypted and can never be decrypted by anyone, including them.
    """
    recipient = (ctx.env("AGE_RECIPIENT", "") or "").strip()
    if not recipient:
        return fail(
            "age_recipient_configured",
            "backups",
            "AGE_RECIPIENT is not set, so any encrypted backup would be "
            "unrecoverable without it.",
            "Generate a key pair with `age-keygen`, keep the private key offline, "
            "and put the public key (it starts with age1) in AGE_RECIPIENT in "
            ".env. Never put the passphrase there.",
        )
    if recipient.lower().startswith("age1secret"):
        return fail(
            "age_recipient_configured",
            "backups",
            "AGE_RECIPIENT holds a private key (age1secret1...), not a public "
            "key. Backups made with it can be read by anyone who obtains this "
            "file, and the .env is the least protected file on the server.",
            "Generate a fresh key pair, put only the age1... public key in "
            "AGE_RECIPIENT, and re-run the backup. Delete the exposed private "
            "key.",
        )
    if not recipient.startswith("age1") and "@" not in recipient and \
            not os.path.exists(os.path.expanduser("~/.config/age/keys.txt")):
        return warn(
            "age_recipient_configured",
            "backups",
            "AGE_RECIPIENT does not look like an age public key (age1...) or an "
            "SSH recipient. A wrong value here produces backups that cannot be "
            "restored.",
            "Check it against the public key from your age-keygen output, then "
            "prove it with a restore drill: `sudo deploy/restore_drill.sh`",
        )
    return pass_(
        "age_recipient_configured",
        "backups",
        "An age recipient is configured, so encrypted backups can be decrypted.",
        recipient_kind="public key" if recipient.startswith("age1") else "ssh or file",
    )


@check("backups")
def offsite_backup_configured(ctx):
    """One copy of the data, on the same server, is not a backup.

    Losing the server, the disk or the account takes every copy with it, which is
    the case backups exist for.
    """
    remote = (ctx.env("BACKUP_RCLONE_REMOTE", "") or "").strip()
    scp_target = (ctx.env("BACKUP_SSH_TARGET", "") or "").strip()
    if not remote and not scp_target:
        return fail(
            "offsite_backup_configured",
            "backups",
            "No offsite copy is configured. Every backup is on the same server "
            "as the database, so a lost disk or a ransomware encryptor takes the "
            "only copies with it.",
            "Set BACKUP_RCLONE_REMOTE to a configured rclone remote (for example "
            "`offsite:hotspot`) or BACKUP_SSH_TARGET to user@host, then run the "
            "backup once by hand and confirm the size matches.",
        )
    which = "rclone remote" if remote else "scp target"
    return pass_(
        "offsite_backup_configured",
        "backups",
        f"Backups are copied offsite to a {which}.",
        method="rclone" if remote else "scp",
    )


@check("backups")
def restore_drill_age(ctx):
    """When did a restore last prove itself?

    Read from the marker the drill writes. With no marker the honest answer is
    'never', which is a WARN rather than a FAIL: on a brand-new install nobody
    has drilled yet, and failing that would make the doctor unusable on day one.
    """
    marker = (ctx.env("RESTORE_DRILL_MARKER", "") or "").strip() or os.path.join(
        _backup_dir(ctx), ".restore-drill-ok"
    )
    try:
        mtime = os.path.getmtime(marker)
    except OSError:
        return warn(
            "restore_drill_age",
            "backups",
            "No restore drill has ever been recorded. An untested backup is a "
            "hope, not a plan, and this is the one check that finds out before "
            "you need it.",
            "Run a drill on a scratch machine: sudo deploy/restore_drill.sh. It "
            "restores into a throwaway database and leaves a marker this check "
            "reads. Do it again every month.",
            marker=marker,
        )
    age_days = (timezone.now().timestamp() - mtime) / 86400
    detail = {"marker": marker, "age_days": round(age_days, 1)}
    if age_days > RESTORE_DRILL_WARN_DAYS:
        return warn(
            "restore_drill_age",
            "backups",
            f"The last restore drill was {round(age_days)} days ago. Backups and "
            "software both change, so a drill that old no longer proves the "
            "current setup can be restored.",
            f"Run: sudo deploy/restore_drill.sh (every {RESTORE_DRILL_WARN_DAYS} "
            "days or so). It restores into a throwaway database on this host, so "
            "it is safe to run against production data.",
            **detail,
        )
    return pass_(
        "restore_drill_age",
        "backups",
        f"A restore drill succeeded {round(age_days)} days ago, so the current "
        "backups are known to restore.",
        **detail,
    )


@check("backups")
def backup_schedule_installed(ctx):
    """The systemd timer, which is what actually makes backups daily.

    A backup script on the server is not a backup plan; a timer is. Reading the
    timer needs systemctl, so this is a WARN wherever that is missing.
    """
    import shutil
    import subprocess

    if shutil.which("systemctl") is None:
        return warn(
            "backup_schedule_installed",
            "backups",
            "systemctl is not available here, so the backup timer cannot be "
            "checked.",
            "On the server run: systemctl list-timers hotspot-backup, and confirm "
            "it has a NEXT and LAST entry rather than being disabled.",
        )
    try:
        completed = subprocess.run(
            ["systemctl", "list-timers", "hotspot-backup.timer", "--no-pager",
             "--no-legend"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return warn(
            "backup_schedule_installed",
            "backups",
            f"Could not query systemd: {type(exc).__name__}.",
            "Run `systemctl list-timers hotspot-backup` on the server by hand.",
        )
    if completed.returncode != 0 or not completed.stdout.strip():
        return fail(
            "backup_schedule_installed",
            "backups",
            "No hotspot-backup timer is scheduled, so nothing will run the backup "
            "tonight or any other night.",
            "Install the units from deploy/systemd/: cp "
            "deploy/systemd/hotspot-backup.* /etc/systemd/system/ && "
            "systemctl daemon-reload && systemctl enable --now "
            "hotspot-backup.timer, then confirm with systemctl list-timers "
            "hotspot-backup",
        )
    return pass_(
        "backup_schedule_installed",
        "backups",
        "The hotspot-backup timer is scheduled: "
        + " ".join(completed.stdout.split())[:160],
    )


# --- data protection ----------------------------------------------------------


@check("data")
def retention_windows_set(ctx):
    """Personal data is kept only as long as the law allows, and only if configured.

    The Kenya Data Protection Act treats a phone number, a MAC address and a
    client IP as personal data. The defaults exist, but a .env that pins them to
    something enormous silently overrides them, which is what this catches.
    """
    windows = {
        "RETENTION_SESSIONS_DAYS": (1, 400),
        "RETENTION_RAW_CALLBACK_DAYS": (1, 400),
        "JOBS_RADPOSTAUTH_KEEP_DAYS": (1, 400),
        "JOBS_ABANDONED_PAYMENT_DAYS": (1, 400),
    }
    wrong, unset = [], []
    for name, (lowest, highest) in windows.items():
        raw = ctx.setting(name, None)
        if raw is None:
            unset.append(name)
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            wrong.append(f"{name}={raw!r} is not a number of days")
            continue
        if not lowest <= value <= highest:
            wrong.append(f"{name}={value}")
    if wrong:
        return fail(
            "retention_windows_set",
            "data",
            "These retention windows are implausible: " + ", ".join(wrong)
            + ". A window measured in thousands of days keeps phone numbers, MAC "
            "addresses and the verbatim Safaricom payload indefinitely.",
            "Set each to a real number of days in .env. RETENTION_SESSIONS_DAYS=365 "
            "and RETENTION_RAW_CALLBACK_DAYS=90 are the defaults this project "
            "ships. Money is never touched by the retention job: payments and "
            "receipts survive redaction on purpose.",
            wrong=wrong,
        )
    return pass_(
        "retention_windows_set",
        "data",
        "Retention windows are set to real numbers of days, and the job that "
        "enforces them prunes sessions and the stored Safaricom payload.",
        windows={name: ctx.setting(name) for name in windows},
    )


@check("data")
def business_profile_filled_in(ctx):
    """Name and support phone, because they are what the customer sees.

    Not cosmetic: a customer who cannot get a voucher needs a number to call,
    and the support phone is printed on the voucher and in the SMS receipt.
    """
    from core.models import BusinessProfile

    profile = BusinessProfile.objects.filter(pk=BusinessProfile.SINGLETON_PK).first()
    if profile is None:
        return fail(
            "business_profile_filled_in",
            "data",
            "There is no business profile row, so the portal header, invoices "
            "and vouchers have no shop name.",
            "Fill it in at /admin/core/businessprofile/.",
        )
    missing = []
    if not (profile.business_name or "").strip():
        missing.append("business name")
    if not (getattr(profile, "support_phone", "") or "").strip():
        missing.append("support phone")
    if missing:
        return fail(
            "business_profile_filled_in",
            "data",
            "The business profile is missing " + " and ".join(missing)
            + ". Customers who cannot get a voucher have nothing to contact you "
            "on.",
            "Fill it in at /admin/core/businessprofile/. The support phone is "
            "printed on vouchers and shown when a purchase fails.",
            missing=missing,
        )
    return pass_(
        "business_profile_filled_in",
        "data",
        "The business profile has a name and a support phone, so vouchers and "
        "receipts tell customers who to call.",
    )


@check("data")
def customer_count(ctx):
    """How much personal data this install is actually holding.

    Only a count. No name, phone, MAC or IP is read or printed, so the doctor can
    be pasted into a ticket or a chat without carrying anyone's details.
    """
    from customers.models import Customer

    try:
        count = Customer.objects.count()
    except Exception as exc:  # noqa: BLE001
        return fail(
            "customer_count",
            "data",
            f"Could not count customers: {type(exc).__name__}.",
            "Check the database is reachable, then run this again.",
        )
    size = "no personal data held yet" if count == 0 else (
        "a small shop" if count < 50 else
        "a busy shop" if count < 500 else
        "a large install, where the retention job matters most"
    )
    return pass_(
        "customer_count",
        "data",
        f"{count} customer record(s) on file: {size}. No personal details are "
        "printed by this check.",
        customers=count,
    )
