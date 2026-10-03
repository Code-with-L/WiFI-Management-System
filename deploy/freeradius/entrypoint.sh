#!/bin/sh
# Render the database credentials into the sql config, then run radiusd.
#
# FreeRADIUS expands $ENV{} at the top level of a config file but not inside the
# driver's sub-block, so $ENV{RADIUS_DB_HOST} in postgresql { ... } silently
# leaves `server` empty and libpq falls back to the local Unix socket. The build
# therefore writes @@TOKEN@@ placeholders (see patch-sql.sh) and this script
# substitutes the real values here, so no secret is ever baked into the image.
set -e

SQL=/etc/freeradius/mods-available/sql
CLIENTS=/etc/freeradius/clients.conf

: "${RADIUS_DB_HOST:?RADIUS_DB_HOST is required}"
: "${RADIUS_DB_PORT:?RADIUS_DB_PORT is required}"
: "${RADIUS_DB_NAME:?RADIUS_DB_NAME is required}"
: "${RADIUS_DB_USER:?RADIUS_DB_USER is required}"
: "${RADIUS_DB_PASSWORD:?RADIUS_DB_PASSWORD is required}"
: "${RADIUS_SHARED_SECRET:?RADIUS_SHARED_SECRET is required}"
: "${RADIUS_LOCAL_TEST_SECRET:?RADIUS_LOCAL_TEST_SECRET is required}"
: "${RADIUS_CLIENT_NET:?RADIUS_CLIENT_NET is required}"

# Escape characters that are special on the right-hand side of sed.
escape() { printf '%s' "$1" | sed -e 's/[\\&|]/\\&/g'; }

if grep -q '@@DB_HOST@@' "$SQL"; then
    sed -i \
        -e "s|@@DB_HOST@@|$(escape "$RADIUS_DB_HOST")|" \
        -e "s|@@DB_PORT@@|$(escape "$RADIUS_DB_PORT")|" \
        -e "s|@@DB_USER@@|$(escape "$RADIUS_DB_USER")|" \
        -e "s|@@DB_PASSWORD@@|$(escape "$RADIUS_DB_PASSWORD")|" \
        -e "s|\$ENV{RADIUS_DB_NAME}|$(escape "$RADIUS_DB_NAME")|" \
        "$SQL"
fi

# Same story in clients.conf: $ENV{} does not expand here, so an unset value
# becomes an empty ipv4addr and radiusd refuses to start.
sed -i \
    -e "s|@@CLIENT_NET@@|$(escape "$RADIUS_CLIENT_NET")|" \
    -e "s|@@SHARED_SECRET@@|$(escape "$RADIUS_SHARED_SECRET")|" \
    -e "s|@@LOCAL_TEST_SECRET@@|$(escape "$RADIUS_LOCAL_TEST_SECRET")|" \
    "$CLIENTS"

for file in "$SQL" "$CLIENTS"; do
    if grep -q '@@' "$file"; then
        echo "entrypoint: unrendered placeholders remain in $file" >&2
        exit 1
    fi
done

# Optional extra client so `manage.py check_radius_accounting` can send packets
# from another container on the Compose network. Any request from an address
# FreeRADIUS does not know is dropped with "unknown client", so this is what
# makes the check possible from the web container.
#
# Leave RADIUS_CHECK_CLIENT_NET unset in production: only the router should be
# able to submit accounting.
if [ -n "${RADIUS_CHECK_CLIENT_NET:-}" ]; then
    cat >> "$CLIENTS" <<EOF

client accounting-check {
    ipv4addr  = ${RADIUS_CHECK_CLIENT_NET}
    secret    = ${RADIUS_LOCAL_TEST_SECRET}
    shortname = accounting-check
    require_message_authenticator = no
}
EOF
fi

exec freeradius -f -l stdout