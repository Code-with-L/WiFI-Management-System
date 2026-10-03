#!/bin/sh
# Point the stock sql module at our PostgreSQL database and the dynamic views.
#
# The stock mods-available/sql is PATCHED rather than replaced: it contains
# definitions (notably the accounting `reference` expression) whose expansion
# FreeRADIUS performs at parse time. Hand-writing a replacement drops those and
# the daemon then refuses to start with errors like
#   Reference "${group_attribute}" not found
#   %{tolower:type....query}  ^ Unknown module
#
# Run once at image build. Idempotent: a second run finds nothing to change.
set -e

SQL=/etc/freeradius/mods-available/sql

if [ ! -f "$SQL" ]; then
    echo "patch-sql: $SQL not found" >&2
    exit 1
fi

before=$(cat "$SQL")

# 1. Dialect + driver. Whitespace around `=` varies between releases, so match
#    it loosely rather than assuming one space.
sed -i 's|^\([[:space:]]*\)dialect[[:space:]]*=[[:space:]]*"sqlite"|\1dialect = "postgresql"|' "$SQL"
sed -i 's|^\([[:space:]]*\)driver[[:space:]]*=[[:space:]]*"rlm_sql_null"|\1driver = "rlm_sql_postgresql"|' "$SQL"

# 2. Database name from the environment.
sed -i 's|^\([[:space:]]*\)radius_db = "radius"|\1radius_db = "$ENV{RADIUS_DB_NAME}"|' "$SQL"

# 3. Read the dynamic views instead of the static tables. Session-Timeout and
#    the remaining data allowance are computed per login by these views.
sed -i 's|^\([[:space:]]*\)authcheck_table = "radcheck"|\1authcheck_table = "radius_check_v"|' "$SQL"
sed -i 's|^\([[:space:]]*\)authreply_table = "radreply"|\1authreply_table = "radius_reply_v"|' "$SQL"

# 4. Clients live in clients.conf and groups are unused, so skip those queries.
#    (They are still parsed, which is why group_attribute must stay defined.)
sed -i 's|^\([[:space:]]*\)client_table = "nas"|\1read_groups = no\n\1read_profiles = no\n\1read_clients = no\n\1client_table = "nas"|' "$SQL"

# 5. Match the username on User-Name (the voucher code).
sed -i 's|^\([[:space:]]*\)delete_stale_sessions = yes|\1sql_user_name = "%{User-Name}"\n\1delete_stale_sessions = yes|' "$SQL"

# 6. Database connection settings.
#
#    They belong at the TOP LEVEL of the sql{} block, not inside postgresql {}.
#    Verified against freeradius-server 3.2.10: with them in the driver
#    sub-block the daemon parses fine but `server` stays empty and libpq falls
#    back to the local Unix socket:
#        rlm_sql_postgresql: Connection failed: connection to server on socket
#        "/var/run/postgresql/.s.PGSQL.5432" failed
#
#    Values are @@TOKEN@@ placeholders rendered by entrypoint.sh from the real
#    environment at container start, so no secret is baked into the image.
sed -i 's|^\([[:space:]]*\)dialect = "postgresql"|\1dialect = "postgresql"\n\1server = "@@DB_HOST@@"\n\1port = @@DB_PORT@@\n\1login = "@@DB_USER@@"\n\1password = "@@DB_PASSWORD@@"|' "$SQL"

if [ "$before" = "$(cat "$SQL")" ]; then
    echo "patch-sql: no changes (already applied?)"
fi

# 7. Remove the accounting query-selection expression.
#
#    The stock accounting section picks a query file by name:
#        reference = "%{tolower:type.%{%{Acct-Status-Type}:-%{Request-Processing-Stage}}.query}"
#    No `type.*.query` files ship in this distribution, and FreeRADIUS 3.2.x
#    cannot expand the expression at parse time. With the sql module enabled it
#    refuses to start with:
#        queries.conf[285]: %{tolower:type....query}
#        queries.conf[285]:   ^ Unknown module
#    (The stock image hides this because it ships with the sql module *disabled*.)
#    Dropping the line makes radiusd fall back to the default accounting
#    queries, which is what a single-database hotspot wants.
QUERIES=/etc/freeradius/mods-config/sql/main/postgresql/queries.conf
if [ -f "$QUERIES" ]; then
    sed -i '/reference = "%{tolower:/d' "$QUERIES"
    if grep -q 'reference = "%{tolower:' "$QUERIES"; then
        echo "patch-sql: could not remove the accounting reference" >&2
        exit 1
    fi
fi

# Fail loudly rather than shipping a half-patched config.
grep -q 'radius_check_v' "$SQL" || { echo "patch-sql: authcheck_table not patched" >&2; exit 1; }
grep -q 'radius_reply_v' "$SQL" || { echo "patch-sql: authreply_table not patched" >&2; exit 1; }
grep -q 'rlm_sql_postgresql' "$SQL" || { echo "patch-sql: driver not patched" >&2; exit 1; }
grep -q '@@DB_PASSWORD@@' "$SQL" || { echo "patch-sql: credential placeholders not added" >&2; exit 1; }
# The driver must NOT be the place the credentials live (see step 6).
if awk '/^\tpostgresql \{/,/^\t\}/' "$SQL" | grep -q '@@DB_PASSWORD@@'; then
    echo "patch-sql: credentials must be at the top level, not in postgresql{}" >&2
    exit 1
fi
grep -q 'group_attribute' "$SQL" || { echo "patch-sql: group_attribute missing (needed to parse)" >&2; exit 1; }

echo "patch-sql: OK"