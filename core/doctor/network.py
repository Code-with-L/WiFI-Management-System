"""NETWORK: what can the outside world actually reach, and does it answer?

Every check here is best effort. The doctor is run from the web container, from
a laptop, and from a CI runner, and only some of those can see the public
internet. A check that cannot run says so and skips rather than guessing, and a
skip is a WARN, never a PASS.

The callback probe deliberately sends a wrong secret and expects a 404. That is
the safe direction: a correct probe would create a real payment state, and a
wrong secret must never authenticate.
"""

from __future__ import annotations

import socket
import ssl
import urllib.error
import urllib.request
from datetime import datetime, timezone

from .base import check, fail, pass_, warn

#: A certificate inside this many days is a WARN; the operator needs to renew
#: before it expires, not on the day.
CERT_WARN_DAYS = 21

HTTP_TIMEOUT = 8.0


# --- published ports ----------------------------------------------------------


@check("network")
def compose_ports_published(ctx):
    """Only loopback gunicorn and the RADIUS bind IP may be published.

    Reading this from the running Docker means it describes the container that is
    actually serving, not what the yaml once said.
    """
    try:
        import json
        import subprocess

        completed = subprocess.run(
            ["docker", "compose", "ps", "--format", "json"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return _skipped(
            "compose_ports_published",
            f"Could not ask Docker which ports are published: {type(exc).__name__}. "
            "This check needs the docker CLI, which is only present where the "
            "stack is running.",
        )
    if completed.returncode != 0:
        return _skipped(
            "compose_ports_published",
            "docker compose ps did not run here, so the published ports cannot "
            "be read.",
        )

    rows = []
    for line in completed.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    if not rows:
        return _skipped(
            "compose_ports_published",
            "The docker compose project is not running from this directory, so "
            "there are no published ports to check.",
        )

    published, unexpected = [], []
    for row in rows:
        service = row.get("Service", "?")
        publishers = (row.get("Publishers") or [])
        for publisher in publishers:
            url = publisher.get("URL", "")
            published_port = publisher.get("PublishedPort")
            target = publisher.get("TargetPort")
            if not published_port:
                continue
            label = f"{service}:{published_port}->{target} on {url or '0.0.0.0'}"
            published.append(label)
            if service == "web" and published_port == 8000:
                if url != "127.0.0.1":
                    unexpected.append(
                        f"{label} - gunicorn is reachable from any host, and "
                        "Django admin is on it"
                    )
            elif service == "db" and published_port == 5432:
                unexpected.append(f"{label} - Postgres is reachable from the internet")
            elif service == "redis" and published_port == 6379:
                unexpected.append(f"{label} - Redis is reachable from the internet")

    if unexpected:
        return fail(
            "compose_ports_published",
            "network",
            "Services are published more widely than they should be: "
            + "; ".join(unexpected)
            + ".",
            "Add the deploy override before starting the stack: cp "
            "deploy/docker-compose.override.example.yml "
            "docker-compose.override.yml. It pins the subnet, binds gunicorn to "
            "127.0.0.1 and publishes nothing for db or redis. Then "
            "`docker compose down && docker compose up -d`.",
            published=published,
        )
    return pass_(
        "compose_ports_published",
        "network",
        "Only expected ports are published: " + ("; ".join(published) or "none"),
        published=published,
    )


# --- public HTTPS -------------------------------------------------------------


def _public_url(ctx):
    domain = (ctx.setting("PORTAL_DOMAIN", "") or "").strip()
    return f"https://{domain}" if domain else ""


def _get(url, *, timeout=HTTP_TIMEOUT, method="GET"):
    request = urllib.request.Request(url, method=method)
    request.add_header("User-Agent", "hotspot-doctor")
    context = ssl.create_default_context()
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=context) as response:
            return response.status, dict(response.headers), response.read(4096)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), b""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ConnectionError(type(exc).__name__) from exc


@check("network")
def portal_domain_resolves(ctx):
    domain = (ctx.setting("PORTAL_DOMAIN", "") or "").strip()
    if not domain:
        return fail(
            "portal_domain_resolves",
            "network",
            "PORTAL_DOMAIN is empty, so there is nothing to resolve.",
            "Set PORTAL_DOMAIN to the public hostname and restart web.",
        )
    try:
        addresses = sorted({
            socket.getaddrinfo(domain, 443, proto=socket.IPPROTO_TCP)[4][0]
            for _family, _type, _proto, _canon, sockaddr in [
                socket.getaddrinfo(domain, 443, proto=socket.IPPROTO_TCP)
            ]
        })
    except socket.gaierror as exc:
        return fail(
            "portal_domain_resolves",
            "network",
            f"{domain} does not resolve from this host "
            f"({type(exc).__name__}). Customers cannot reach the shop.",
            "Check the DNS record for the domain points at this server's public "
            "address, and that the record has propagated. Verify from outside: "
            f"nslookup {domain}",
            domain=domain,
        )
    return pass_(
        "portal_domain_resolves",
        "network",
        f"{domain} resolves to {', '.join(addresses)}.",
        domain=domain,
        addresses=addresses,
    )


@check("network")
def healthz_over_public_https(ctx):
    url = _public_url(ctx)
    if not url:
        return fail(
            "healthz_over_public_https",
            "network",
            "PORTAL_DOMAIN is empty, so the public URL cannot be checked.",
            "Set PORTAL_DOMAIN in .env and restart web.",
        )
    try:
        status, _headers, body = _get(f"{url}/healthz")
    except ConnectionError as exc:
        return fail(
            "healthz_over_public_https",
            "network",
            f"{url}/healthz did not answer over HTTPS ({exc}). Either the "
            "certificate is not issued yet, nginx is not running, or nothing "
            "listens on 443.",
            "On the server check: systemctl status nginx, then "
            f"curl -v https://{ctx.setting('PORTAL_DOMAIN', '')}/healthz. If "
            "you are behind Cloudflare, run the doctor from outside the tunnel.",
            url=url,
        )
    if status != 200:
        return fail(
            "healthz_over_public_https",
            "network",
            f"{url}/healthz returned HTTP {status}, not 200. The health endpoint "
            "is what your monitoring and the load balancer check.",
            "Check `docker compose logs --tail 100 web` for the cause. A 502 "
            "usually means gunicorn is not bound to the port nginx expects.",
            url=url,
            status=status,
        )
    return pass_(
        "healthz_over_public_https",
        "network",
        f"{url}/healthz answered 200 over a validated HTTPS connection.",
        url=url,
    )


@check("network")
def certificate_expiry(ctx):
    """How long the served certificate has left.

    Read from the live socket rather than a file, because a certbot renewal that
    succeeded on disk but was never reloaded is exactly the failure this catches.
    """
    domain = (ctx.setting("PORTAL_DOMAIN", "") or "").strip()
    if not domain:
        return fail(
            "certificate_expiry",
            "network",
            "PORTAL_DOMAIN is empty, so there is no certificate to check.",
            "Set PORTAL_DOMAIN in .env and restart web.",
        )
    try:
        context = ssl.create_default_context()
        with socket.create_connection((domain, 443), timeout=HTTP_TIMEOUT) as raw:
            with context.wrap_socket(raw, server_hostname=domain) as tls:
                certificate = tls.getpeercert()
                not_after = certificate.get("notAfter")
    except (OSError, ssl.SSLError, ValueError) as exc:
        return fail(
            "certificate_expiry",
            "network",
            f"Could not read the certificate for {domain}: {type(exc).__name__}. A "
            "self-signed or expired certificate makes every browser show a "
            "warning and stops customers trusting the payment page.",
            "Run certbot renew --dry-run on the server, then reload nginx: "
            "systemctl reload nginx. Check the certificate covers this exact "
            f"hostname ({domain}).",
            domain=domain,
        )
    if not not_after:
        return fail(
            "certificate_expiry",
            "network",
            f"The certificate served for {domain} has no readable expiry date.",
            "Re-issue it: certbot --nginx -d " + domain,
            domain=domain,
        )
    expiry = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
        tzinfo=timezone.utc
    )
    days_left = (expiry - datetime.now(timezone.utc)).days
    detail = {"domain": domain, "expires": expiry.date().isoformat(), "days_left": days_left}
    if days_left < 0:
        return fail(
            "certificate_expiry",
            "network",
            f"The certificate for {domain} expired {abs(days_left)} day(s) ago. "
            "Customers see a security warning and M-Pesa will not call back.",
            "Renew now: certbot --nginx -d " + domain + " && systemctl reload nginx",
            **detail,
        )
    if days_left < CERT_WARN_DAYS:
        return warn(
            "certificate_expiry",
            "network",
            f"The certificate for {domain} expires in {days_left} day(s). "
            "Renewal usually runs every 60 days, so a short remaining life means "
            "renewal is failing.",
            "Check `systemctl status certbot.timer` and the output of "
            f"`certbot renew --dry-run`, then `certbot --nginx -d {domain}`.",
            **detail,
        )
    return pass_(
        "certificate_expiry",
        "network",
        f"The certificate for {domain} is valid for {days_left} more day(s), "
        f"until {expiry.date().isoformat()}.",
        **detail,
    )


@check("network")
def callback_wrong_secret_is_404(ctx):
    """Probe the callback with a wrong secret.

    The real path is never called with a valid secret here: that would create a
    payment state from a made-up payload. What is being proved is that the route
    exists and does not authenticate a bad secret, which is the property that
    stops an attacker from posting fake payment confirmations.
    """
    from payments.daraja import CALLBACK_PATH_PREFIX

    url = _public_url(ctx)
    if not url:
        return fail(
            "callback_wrong_secret_is_404",
            "network",
            "PORTAL_DOMAIN is empty, so the callback cannot be probed.",
            "Set PORTAL_DOMAIN in .env and restart web.",
        )
    probe = f"{url}{CALLBACK_PATH_PREFIX}doctor-probe-not-a-real-secret"
    try:
        status, _headers, _body = _get(probe)
    except ConnectionError as exc:
        return fail(
            "callback_wrong_secret_is_404",
            "network",
            f"The callback path did not answer ({exc}). Safaricom cannot deliver "
            "payment confirmations, so paid customers never get a voucher.",
            f"From the server run: curl -i {probe}. A 502 means nginx is not "
            "reaching gunicorn; a timeout means nothing is listening on 443.",
            url=probe,
        )
    # 403 is acceptable: the route exists and refused. Anything 2xx is not.
    if status in (403, 404):
        return pass_(
            "callback_wrong_secret_is_404",
            "network",
            f"A wrong-secret probe of the callback returned {status}, so the "
            "route is not open to forged confirmations.",
            url=f"{url}{CALLBACK_PATH_PREFIX}<secret>",
            status=status,
        )
    if 200 <= status < 300:
        return fail(
            "callback_wrong_secret_is_404",
            "network",
            f"A wrong-secret probe of the callback returned {status}. That means "
            "the callback accepted a request it should have refused.",
            "Check MPESA_CALLBACK_SECRET in .env is set and that the view "
            "compares it. Restart web after any change.",
            url=probe,
            status=status,
        )
    return warn(
        "callback_wrong_secret_is_404",
        "network",
        f"A wrong-secret probe returned {status}, which is neither the expected "
        "404 nor a success.",
        f"From the server run: curl -i {probe} and check the response is a 404.",
        url=probe,
        status=status,
    )


def _skipped(name, why):
    """A check that could not run here. WARN, never PASS."""
    return warn(
        name,
        "network",
        f"Skipped: {why}",
        "Run this on the server, or from a host that can see the public "
        "internet, for the full picture.",
    )
