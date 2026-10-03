"""Dynamic views read by FreeRADIUS instead of the raw radcheck/radreply tables.

NOTE: 0001_initial must be generated with `python manage.py makemigrations radius`
because AccountingLink has a FK to sessions_log.SessionLog and the dependency name
depends on your sessions_log migration history.
"""
from django.db import migrations

# Reject at login when the voucher's data allowance is already used up.
CHECK_VIEW = """
CREATE OR REPLACE VIEW radius_check_v AS
SELECT c.id::bigint AS id, c.username, c.attribute, c.op, c.value
FROM radcheck c
UNION ALL
SELECT -l.id::bigint, l.username, 'Auth-Type'::text, ':='::varchar(2), 'Reject'::text
FROM radius_voucherlimit l
WHERE l.total_bytes IS NOT NULL
  AND l.total_bytes <= (
        SELECT COALESCE(SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0)), 0)
        FROM radacct a WHERE a.username = l.username)
"""

# Per-login computed attributes: Session-Timeout and REMAINING bytes (split in Total-Limit + Gigawords).
#
# clock_timestamp() rather than now(): now() is the *transaction* start time, so
# inside a long transaction the remaining time is overstated. FreeRADIUS reads
# this in autocommit where the two agree, but wall-clock time is what the value
# actually means, so it is used directly.
REPLY_VIEW = """
CREATE OR REPLACE VIEW radius_reply_v AS
SELECT r.id::bigint AS id, r.username, r.attribute, r.op, r.value
FROM radreply r
UNION ALL
SELECT -(l.id::bigint * 10 + 1), l.username, 'Session-Timeout'::text, ':='::varchar(2),
       LEAST(GREATEST(CEIL(EXTRACT(EPOCH FROM (l.expires_at - clock_timestamp()))), 1),
             l.max_session_seconds)::bigint::text
FROM radius_voucherlimit l
UNION ALL
SELECT -(l.id::bigint * 10 + 2), l.username, 'Mikrotik-Total-Limit'::text, ':='::varchar(2),
       MOD(rem.bytes, 4294967296)::text
FROM radius_voucherlimit l
CROSS JOIN LATERAL (
    SELECT GREATEST(
             l.total_bytes - COALESCE(
                 (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
                  FROM radacct a WHERE a.username = l.username), 0),
             0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL
UNION ALL
SELECT -(l.id::bigint * 10 + 3), l.username, 'Mikrotik-Total-Limit-Gigawords'::text, ':='::varchar(2),
       (rem.bytes / 4294967296)::text
FROM radius_voucherlimit l
CROSS JOIN LATERAL (
    SELECT GREATEST(
             l.total_bytes - COALESCE(
                 (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
                  FROM radacct a WHERE a.username = l.username), 0),
             0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL AND rem.bytes >= 4294967296
"""


class Migration(migrations.Migration):
    dependencies = [("radius", "0001_initial")]

    operations = [
        migrations.RunSQL(CHECK_VIEW, reverse_sql="DROP VIEW IF EXISTS radius_check_v"),
        migrations.RunSQL(REPLY_VIEW, reverse_sql="DROP VIEW IF EXISTS radius_reply_v"),
    ]
