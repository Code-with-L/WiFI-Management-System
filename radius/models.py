"""Tables matching the stock FreeRADIUS 3.2 PostgreSQL schema, plus three helper tables.

Column names/types intentionally mirror raddb/mods-config/sql/main/postgresql/schema.sql
so the stock rlm_sql queries work unchanged. Helper tables (not part of the stock schema):
  * VoucherLimit      - per-voucher expiry/data cap read by the dynamic SQL views
  * AccountingLink    - radacct row  <->  sessions_log.SessionLog mapping (idempotent ingest)
  * IngestCheckpoint  - high-water mark for the accounting poller
"""
from django.db import models
from django.db.models.functions import Now

from core.models import TimeStampedModel


class Nas(models.Model):
    """Stock `nas` table. Kept for schema parity; clients are defined in clients.conf
    (read_clients = no), so the secret column is NOT used. Do not store secrets here."""

    nasname = models.TextField()
    shortname = models.TextField(null=True, blank=True)
    type = models.TextField(default="other")
    ports = models.IntegerField(null=True, blank=True)
    secret = models.TextField(default="")
    server = models.TextField(null=True, blank=True)
    community = models.TextField(null=True, blank=True)
    description = models.TextField(null=True, blank=True, default="RADIUS Client")

    class Meta:
        db_table = "nas"
        indexes = [models.Index(fields=["nasname"], name="nas_nasname")]


class Nasreload(models.Model):
    """Stock `nasreload` table: the last time each NAS was seen rebooting.

    Not optional. FreeRADIUS's own postgresql queries.conf joins this in
    `simul_count_query` / `simul_verify_query` (to avoid counting sessions that
    died with the router) and writes it in the `accounting-on` handler. Omitting
    it makes every authentication fail at runtime with
        ERROR: relation "nasreload" does not exist
    so it is created here alongside the rest of the stock schema.
    """

    # Primary key is the address, matching raddb/mods-config/sql schema.sql.
    nasipaddress = models.GenericIPAddressField(primary_key=True)
    reloadtime = models.DateTimeField()

    class Meta:
        db_table = "nasreload"


class Radcheck(models.Model):
    username = models.TextField(default="")
    attribute = models.TextField(default="")
    op = models.CharField(max_length=2, default=":=")
    value = models.TextField(default="")

    class Meta:
        db_table = "radcheck"
        indexes = [models.Index(fields=["username", "attribute"], name="radcheck_user_attr_idx")]


class Radreply(models.Model):
    username = models.TextField(default="")
    attribute = models.TextField(default="")
    op = models.CharField(max_length=2, default="=")
    value = models.TextField(default="")

    class Meta:
        db_table = "radreply"
        indexes = [models.Index(fields=["username", "attribute"], name="radreply_user_attr_idx")]


class Radusergroup(models.Model):
    username = models.TextField(default="")
    groupname = models.TextField(default="")
    priority = models.IntegerField(default=1)

    class Meta:
        db_table = "radusergroup"
        indexes = [models.Index(fields=["username"], name="radusergroup_user_idx")]


class Radgroupcheck(models.Model):
    groupname = models.TextField(default="")
    attribute = models.TextField(default="")
    op = models.CharField(max_length=2, default=":=")
    value = models.TextField(default="")

    class Meta:
        db_table = "radgroupcheck"
        indexes = [models.Index(fields=["groupname", "attribute"], name="radgroupcheck_grp_attr_idx")]


class Radgroupreply(models.Model):
    groupname = models.TextField(default="")
    attribute = models.TextField(default="")
    op = models.CharField(max_length=2, default="=")
    value = models.TextField(default="")

    class Meta:
        db_table = "radgroupreply"
        indexes = [models.Index(fields=["groupname", "attribute"], name="radgroupreply_grp_attr_idx")]


class Radacct(models.Model):
    radacctid = models.BigAutoField(primary_key=True)
    acctsessionid = models.TextField()
    acctuniqueid = models.TextField(unique=True)
    username = models.TextField(null=True, blank=True)
    groupname = models.TextField(null=True, blank=True)
    realm = models.TextField(null=True, blank=True)
    nasipaddress = models.GenericIPAddressField()
    nasportid = models.TextField(null=True, blank=True)
    nasporttype = models.TextField(null=True, blank=True)
    acctstarttime = models.DateTimeField(null=True, blank=True)
    acctupdatetime = models.DateTimeField(null=True, blank=True)
    acctstoptime = models.DateTimeField(null=True, blank=True)
    acctinterval = models.BigIntegerField(null=True, blank=True)
    acctsessiontime = models.BigIntegerField(null=True, blank=True)
    acctauthentic = models.TextField(null=True, blank=True)
    connectinfo_start = models.TextField(null=True, blank=True)
    connectinfo_stop = models.TextField(null=True, blank=True)
    acctinputoctets = models.BigIntegerField(null=True, blank=True)
    acctoutputoctets = models.BigIntegerField(null=True, blank=True)
    calledstationid = models.TextField(null=True, blank=True)
    callingstationid = models.TextField(null=True, blank=True)
    acctterminatecause = models.TextField(null=True, blank=True)
    servicetype = models.TextField(null=True, blank=True)
    framedprotocol = models.TextField(null=True, blank=True)
    framedipaddress = models.GenericIPAddressField(null=True, blank=True)
    framedipv6address = models.GenericIPAddressField(null=True, blank=True)
    framedipv6prefix = models.GenericIPAddressField(null=True, blank=True)
    framedinterfaceid = models.TextField(null=True, blank=True)
    delegatedipv6prefix = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        db_table = "radacct"
        indexes = [
            models.Index(fields=["username"], name="radacct_username_idx"),
            models.Index(fields=["framedipaddress"], name="radacct_framedip_idx"),
            models.Index(fields=["acctsessionid"], name="radacct_sessionid_idx"),
            models.Index(fields=["acctsessiontime"], name="radacct_sessiontime_idx"),
            models.Index(fields=["acctstarttime"], name="radacct_starttime_idx"),
            models.Index(fields=["acctinterval"], name="radacct_interval_idx"),
            models.Index(fields=["acctstoptime"], name="radacct_stoptime_idx"),
            models.Index(fields=["acctupdatetime"], name="radacct_updatetime_idx"),
            models.Index(fields=["nasipaddress", "acctstarttime"], name="radacct_nas_start_idx"),
            # Hot path: Simultaneous-Use counting and "open sessions" lookups.
            models.Index(
                fields=["username"],
                name="radacct_open_username_idx",
                condition=models.Q(acctstoptime__isnull=True),
            ),
        ]


class Radpostauth(models.Model):
    id = models.BigAutoField(primary_key=True)
    username = models.TextField()
    # Stock schema column is `pass`, a SQL reserved word. Django also rejects
    # Python field names ending in an underscore, so the attribute is `passwd`
    # while the real column stays `pass`.
    passwd = models.TextField(db_column="pass", blank=True, default="")
    reply = models.TextField(blank=True, default="")
    calledstationid = models.TextField(null=True, blank=True)
    callingstationid = models.TextField(null=True, blank=True)
    authdate = models.DateTimeField(db_default=Now())

    class Meta:
        db_table = "radpostauth"
        indexes = [
            models.Index(fields=["username"], name="radpostauth_username_idx"),
            models.Index(fields=["authdate"], name="radpostauth_authdate_idx"),
        ]


# --------------------------------------------------------------------------
# Helper tables
# --------------------------------------------------------------------------
class VoucherLimit(TimeStampedModel):
    """One row per ACTIVE voucher. Read (via views) by FreeRADIUS at every login to build
    Session-Timeout and the REMAINING data limit. total_bytes NULL = unlimited."""

    username = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    total_bytes = models.BigIntegerField(null=True, blank=True)
    max_session_seconds = models.PositiveIntegerField(default=604800)

    class Meta:
        db_table = "radius_voucherlimit"


class AccountingLink(TimeStampedModel):
    """Maps one radacct session (acctuniqueid) to one SessionLog row."""

    acctuniqueid = models.TextField(unique=True)
    session = models.OneToOneField(
        "sessions_log.SessionLog", on_delete=models.CASCADE, related_name="radius_link"
    )
    closed = models.BooleanField(default=False)

    class Meta:
        db_table = "radius_accountinglink"


class IngestCheckpoint(TimeStampedModel):
    name = models.CharField(max_length=50, unique=True)
    last_run_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "radius_ingestcheckpoint"
