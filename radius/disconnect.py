"""RFC 5176 Disconnect-Request sender (pure stdlib, no third-party dependency).

Why not radclient: it needs freeradius-utils inside the Django image, spawns a process
per session, and takes the shared secret on the command line (visible in `ps`).
Why not pyrad: extra dependency/dictionary files for a ~60-line protocol exchange.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import socket
import struct
from dataclasses import dataclass, field
from typing import Iterable

from django.core.exceptions import ImproperlyConfigured

from . import conf
from .models import Radacct

logger = logging.getLogger(__name__)

CODE_DISCONNECT_REQUEST = 40
CODE_DISCONNECT_ACK = 41
CODE_DISCONNECT_NAK = 42
ATTR_USER_NAME = 1
ATTR_ACCT_SESSION_ID = 44
ATTR_ERROR_CAUSE = 101
ERROR_CAUSE_SESSION_NOT_FOUND = 503


def encode_attribute(attr_type: int, value: bytes) -> bytes:
    if not 0 < len(value) <= 253:
        raise ValueError("RADIUS attribute value must be 1..253 bytes")
    return struct.pack("!BB", attr_type, len(value) + 2) + value


def build_disconnect_request(identifier: int, secret: bytes, attributes: Iterable[bytes]) -> bytes:
    body = b"".join(attributes)
    header = struct.pack("!BBH", CODE_DISCONNECT_REQUEST, identifier, 20 + len(body))
    authenticator = hashlib.md5(header + b"\x00" * 16 + body + secret).digest()  # RFC 5176 s2.3
    return header + authenticator + body


def parse_reply(reply: bytes, request: bytes, secret: bytes) -> tuple[int, int | None]:
    """Validate a Disconnect-ACK/NAK. Returns (code, error_cause). Raises ValueError if invalid."""
    if len(reply) < 20:
        raise ValueError("short reply")
    code, identifier, length = struct.unpack("!BBH", reply[:4])
    if identifier != request[1] or length > len(reply) or length < 20:
        raise ValueError("identifier/length mismatch")
    expected = hashlib.md5(reply[:4] + request[4:20] + reply[20:length] + secret).digest()
    if not hmac.compare_digest(expected, reply[4:20]):
        raise ValueError("bad response authenticator")
    error_cause = None
    pos = 20
    while pos + 2 <= length:
        attr_type, attr_len = reply[pos], reply[pos + 1]
        if attr_len < 2:
            break
        if attr_type == ATTR_ERROR_CAUSE and attr_len == 6:
            error_cause = struct.unpack("!I", reply[pos + 2 : pos + 6])[0]
        pos += attr_len
    return code, error_cause


def send_disconnect(host: str, port: int, secret: bytes, username: str, session_id: str,
                    timeout: int, retries: int) -> tuple[str, int | None]:
    """Returns (status, error_cause); status in {"ack","nak","timeout","error"}. Never raises."""
    identifier = os.urandom(1)[0]
    packet = build_disconnect_request(identifier, secret, [
        encode_attribute(ATTR_USER_NAME, username.encode("utf-8")),
        encode_attribute(ATTR_ACCT_SESSION_ID, session_id.encode("utf-8")),
    ])
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    except OSError:
        return "error", None
    try:
        sock.settimeout(timeout)
        for _ in range(retries + 1):
            try:
                sock.sendto(packet, (host, port))
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                return "error", None
            if addr[0] != host:
                continue
            try:
                code, cause = parse_reply(data, packet, secret)
            except ValueError:
                continue
            if code == CODE_DISCONNECT_ACK:
                return "ack", None
            if code == CODE_DISCONNECT_NAK:
                return "nak", cause
        return "timeout", None
    finally:
        sock.close()


@dataclass
class DisconnectResult:
    attempted: int = 0
    acknowledged: int = 0
    already_gone: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)


def disconnect_usernames(usernames: Iterable[str]) -> DisconnectResult:
    """Disconnect every open radacct session of the given usernames. Never raises."""
    result = DisconnectResult()
    names = sorted({u for u in usernames if u})
    if not names:
        return result
    try:
        sessions = list(
            Radacct.objects.filter(username__in=names, acctstoptime__isnull=True)
            .values_list("username", "acctsessionid", "nasipaddress")
        )
    except Exception:  # DB problem must not break the caller's request
        logger.exception("radius: could not list open sessions")
        result.errors.append("db error while listing sessions")
        return result
    if not sessions:
        return result
    try:
        secret = conf.coa_secret()
    except ImproperlyConfigured as exc:
        result.failed = len(sessions)
        result.errors.append(str(exc))
        logger.error("radius: %s", exc)
        return result

    dead_hosts: set[str] = set()
    for username, session_id, nas_ip in sessions:
        host = conf.COA_HOST_OVERRIDE or str(nas_ip)
        result.attempted += 1
        if host in dead_hosts:  # fail fast: do not wait for timeouts once per session
            result.failed += 1
            continue
        status, cause = send_disconnect(host, conf.COA_PORT, secret, username, session_id,
                                        conf.COA_TIMEOUT, conf.COA_RETRIES)
        if status == "ack":
            result.acknowledged += 1
        elif status == "nak" and cause == ERROR_CAUSE_SESSION_NOT_FOUND:
            result.already_gone += 1
        else:
            result.failed += 1
            if status in ("timeout", "error"):
                dead_hosts.add(host)
            msg = f"disconnect {status} user={username} nas={host}" + (f" cause={cause}" if cause else "")
            result.errors.append(msg)
            logger.warning("radius: %s", msg)  # never log the secret
    return result


def disconnect_voucher(voucher) -> DisconnectResult:
    """Accepts a Voucher instance or a voucher code string."""
    code = voucher if isinstance(voucher, str) else voucher.code
    return disconnect_usernames([code])
