# Pinned to an exact 3.2.x release so a rebuild cannot silently change
# behaviour under you. Override with --build-arg FR_TAG=3.2.9 if needed.
ARG FR_TAG=3.2.10
FROM freeradius/freeradius-server:${FR_TAG}

ENV TZ=UTC
# Trim to what a PAP/CHAP + SQL hotspot needs.
#
# `reject` and `allow` are not optional extras: the stock policy.d/filter
# references them, and radiusd refuses to load the virtual server without them
# ("Failed to find \"reject\" as a module or policy").
RUN rm -f /etc/freeradius/mods-enabled/* /etc/freeradius/sites-enabled/* \
  && cd /etc/freeradius/mods-enabled \
  && for m in preprocess chap pap expiration sql acct_unique attr_filter \
             reject allow always expr files; do ln -s ../mods-available/$m $m; done \
  && ln -s ../sites-available/default /etc/freeradius/sites-enabled/default \
  && sed -i 's/proxy_requests *= *yes/proxy_requests = no/' /etc/freeradius/radiusd.conf \
  && sed -i '0,/^\([[:space:]]*\)auth = no/s//\1auth = yes/' /etc/freeradius/radiusd.conf \
  && grep -q 'proxy_requests = no' /etc/freeradius/radiusd.conf \
  && grep -q 'auth = yes' /etc/freeradius/radiusd.conf

COPY patch-sql.sh /tmp/patch-sql.sh
# Patch the stock sql module rather than replacing it: see the script's header.
RUN sh /tmp/patch-sql.sh && rm -f /tmp/patch-sql.sh

COPY default /etc/freeradius/sites-available/default
COPY clients.conf /etc/freeradius/clients.conf
COPY entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh \
 && chown -R freeradius:freeradius /etc/freeradius 2>/dev/null || true

EXPOSE 1812/udp 1813/udp
# Never run with -X in production: debug output prints passwords.
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
