"""Send a machine-readable reason on Access-Reject.

The hotspot login page maps `Reply-Message` codes to plain-language text, so it
can say "your data is finished" instead of whatever the router happens to call it.
This adds the reason codes for every rejection this project can explain:

    DEVICE_LIMIT   the voucher already has Simultaneous-Use sessions open
    DATA_FINISHED  the data allowance is used up
    EXPIRED        expires_at has passed but the sweep has not run yet

Why the reply view and not the check view, and why one row with a CASE:

* rlm_sql hands *check* items to the request list, but a Reply-Message arriving
  as a check item does not reach the client. Verified with `freeradius -X`:
  `&request:Reply-Message` and `&reply:Reply-Message` were both empty at
  post-auth, and the page fell back to the generic message. Reply items *are*
  delivered - Session-Timeout and Mikrotik-Rate-Limit arrive that way.
* Setting the codes from unlang in sites-enabled/default proved unreliable.
  rlm_expiration signals an expired account with `userlock`, not `reject`, and an
  `if` block placed after `sql` in the `session` section overwrites the section's
  return code, which turned a Simultaneous-Use rejection into an accept. Both are
  avoided by not branching on rcode at all.
* A single row keeps exactly one Reply-Message on the wire even when several
  conditions hold. The order matches the precedence login.html checks in.

Row ids are synthetic, used only for row identity inside the UNION ALL, and must
not collide with the table's own ids or with each other. 0002's rows already use
-(id * 10 + 1..3), so 4 is free.
"""

from django.db import migrations

# "The allowance is used up", mirroring the check view's reject condition.
USED_UP = """l.total_bytes IS NOT NULL
  AND l.total_bytes <= COALESCE((SELECT SUM(COALESCE(a.acctinputoctets, 0)
                                            + COALESCE(a.acctoutputoctets, 0))
                                   FROM radacct a WHERE a.username = l.username), 0)"""

# Open sessions at or above Simultaneous-Use. Mirrors FreeRADIUS's own stock
# simultanous-use queries, including the nasreload freshness join.
OVER_DEVICE_LIMIT = """COALESCE((SELECT COUNT(a.radacctid)
                        FROM radacct a
                        LEFT JOIN nasreload n ON n.nasipaddress = a.nasipaddress
                        WHERE a.username = l.username AND a.acctstoptime IS NULL
                          AND (a.acctstarttime > n.reloadtime OR n.reloadtime IS NULL)), 0)
       >= COALESCE((SELECT c.value::int FROM radcheck c
                    WHERE c.username = l.username AND c.attribute = 'Simultaneous-Use'
                    LIMIT 1), 1)"""

# 0002's definition, unchanged, so a rollback restores exactly that.
REVERSE_REPLY_VIEW = """
DROP VIEW IF EXISTS radius_reply_v;
CREATE VIEW radius_reply_v AS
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
    SELECT GREATEST(l.total_bytes - COALESCE(
             (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
              FROM radacct a WHERE a.username = l.username), 0), 0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL
UNION ALL
SELECT -(l.id::bigint * 10 + 3), l.username, 'Mikrotik-Total-Limit-Gigawords'::text, ':='::varchar(2),
       (rem.bytes / 4294967296)::text
FROM radius_voucherlimit l
CROSS JOIN LATERAL (
    SELECT GREATEST(l.total_bytes - COALESCE(
             (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
              FROM radacct a WHERE a.username = l.username), 0), 0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL AND rem.bytes >= 4294967296
"""

REPLY_VIEW = f"""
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
    SELECT GREATEST(l.total_bytes - COALESCE(
             (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
              FROM radacct a WHERE a.username = l.username), 0), 0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL
UNION ALL
SELECT -(l.id::bigint * 10 + 3), l.username, 'Mikrotik-Total-Limit-Gigawords'::text, ':='::varchar(2),
       (rem.bytes / 4294967296)::text
FROM radius_voucherlimit l
CROSS JOIN LATERAL (
    SELECT GREATEST(l.total_bytes - COALESCE(
             (SELECT SUM(COALESCE(a.acctinputoctets, 0) + COALESCE(a.acctoutputoctets, 0))
              FROM radacct a WHERE a.username = l.username), 0), 0)::bigint AS bytes
) rem
WHERE l.total_bytes IS NOT NULL AND rem.bytes >= 4294967296
UNION ALL
SELECT -(l.id::bigint * 10 + 4), l.username, 'Reply-Message'::text, ':='::varchar(2),
       CASE
           WHEN {OVER_DEVICE_LIMIT} THEN 'DEVICE_LIMIT'
           WHEN {USED_UP} THEN 'DATA_FINISHED'
           WHEN l.expires_at <= clock_timestamp() THEN 'EXPIRED'
       END
FROM radius_voucherlimit l
WHERE {OVER_DEVICE_LIMIT}
   OR ({USED_UP})
   OR l.expires_at <= clock_timestamp()
"""


class Migration(migrations.Migration):

    dependencies = [("radius", "0003_nasreload")]

    operations = [
        migrations.RunSQL(REPLY_VIEW, reverse_sql=REVERSE_REPLY_VIEW),
    ]