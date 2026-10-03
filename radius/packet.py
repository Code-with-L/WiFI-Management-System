"""Minimal RADIUS Accounting-Request encoder.

Used by the live accounting check (`check_radius_accounting`) and covered by
unit tests, so the integration check needs no extra binary in the image.

Only the attributes the hotspot cares about are encoded. Accounting-Requests use
a client-chosen Request Authenticator and need no response validation beyond the
identifier, so no MD5 / Message-Authenticator handling is required here.
"""

import hashlib
import os
import socket
import struct
import uuid

CODE_ACCOUNTING_REQUEST = 4
CODE_ACCOUNTING_RESPONSE = 5

# Attribute types (RFC 2865 / 2866).
ATTR_USER_NAME = 1
ATTR_NAS_IP_ADDRESS = 4
ATTR_NAS_PORT = 5
ATTR_FRAMED_PROTOCOL = 7
ATTR_FRAMED_IP_ADDRESS = 8
ATTR_CALLED_STATION_ID = 30
ATTR_CALLING_STATION_ID = 31
ATTR_ACCT_STATUS_TYPE = 40
ATTR_ACCT_DELAY_TIME = 41
ATTR_ACCT_INPUT_OCTETS = 42
ATTR_ACCT_OUTPUT_OCTETS = 43
ATTR_ACCT_SESSION_ID = 44
ATTR_ACCT_AUTHENTIC = 45
ATTR_ACCT_SESSION_TIME = 46
ATTR_ACCT_TERMINATE_CAUSE = 49

ACCT_START = 1
ACCT_STOP = 2
ACCT_INTERIM_UPDATE = 3

FMT_PPP = 1


def _attr(attr_type: int, value: bytes) -> bytes:
    return struct.pack("!BB", attr_type, len(value) + 2) + value


def _text(attr_type: int, value: str) -> bytes:
    return _attr(attr_type, value.encode("utf-8"))


def _integer(attr_type: int, value: int) -> bytes:
    return _attr(attr_type, struct.pack("!I", value))


def _ipv4(attr_type: int, address: str) -> bytes:
    return _attr(attr_type, socket.inet_aton(address))


def encode_accounting_request(identifier: int, attributes: bytes, secret: str | None = None) -> bytes:
    """Wrap encoded attributes in an Accounting-Request header.

    FreeRADIUS 3 verifies the Request Authenticator of an Accounting-Request as
    MD5(Code + ID + Length + 16 zero bytes + Attributes + Secret), the same way
    radclient computes it; a random authenticator is rejected with "invalid
    Request Authenticator! (Shared secret is incorrect.)".

    No Message-Authenticator is sent: both clients in clients.conf set
    `require_message_authenticator = no`, and radiusd rejects the packet if the
    attribute is present but does not verify.
    """
    length = 20 + len(attributes)
    header = struct.pack("!BBH", CODE_ACCOUNTING_REQUEST, identifier, length)
    if secret is None:
        # RFC 2866 allows a random authenticator, but FreeRADIUS will not
        # verify it, so this form is only useful for offline inspection.
        return header + os.urandom(16) + attributes

    authenticator = hashlib.md5(header + b"\x00" * 16 + attributes + secret.encode()).digest()
    return header + authenticator + attributes


def encode_start(session_id: str, username: str, mac: str, ip: str, nas_ip: str, *,
                 nas_port: int = 0, identifier: int = 1, secret: str | None = None) -> bytes:
    body = b"".join([
        _text(ATTR_USER_NAME, username),
        _integer(ATTR_ACCT_STATUS_TYPE, ACCT_START),
        _text(ATTR_ACCT_SESSION_ID, session_id),
        _integer(ATTR_ACCT_DELAY_TIME, 0),
        _ipv4(ATTR_NAS_IP_ADDRESS, nas_ip),
        _integer(ATTR_NAS_PORT, nas_port),
        _text(ATTR_CALLING_STATION_ID, mac.replace("-", ":").upper()),
        _ipv4(ATTR_FRAMED_IP_ADDRESS, ip),
        _integer(ATTR_FRAMED_PROTOCOL, FMT_PPP),
        _integer(ATTR_ACCT_AUTHENTIC, 1),
    ])
    return encode_accounting_request(identifier, body, secret)


def encode_interim(session_id: str, username: str, mac: str, ip: str, nas_ip: str, *,
                   session_time: int, in_octets: int, out_octets: int, nas_port: int = 0,
                   identifier: int = 2, secret: str | None = None) -> bytes:
    body = b"".join([
        _text(ATTR_USER_NAME, username),
        _integer(ATTR_ACCT_STATUS_TYPE, ACCT_INTERIM_UPDATE),
        _text(ATTR_ACCT_SESSION_ID, session_id),
        _integer(ATTR_ACCT_DELAY_TIME, 0),
        _ipv4(ATTR_NAS_IP_ADDRESS, nas_ip),
        _integer(ATTR_NAS_PORT, nas_port),
        _text(ATTR_CALLING_STATION_ID, mac.replace("-", ":").upper()),
        _ipv4(ATTR_FRAMED_IP_ADDRESS, ip),
        _integer(ATTR_ACCT_AUTHENTIC, 1),
        _integer(ATTR_ACCT_SESSION_TIME, session_time),
        _integer(ATTR_ACCT_INPUT_OCTETS, in_octets),
        _integer(ATTR_ACCT_OUTPUT_OCTETS, out_octets),
    ])
    return encode_accounting_request(identifier, body, secret)


def encode_stop(session_id: str, username: str, mac: str, ip: str, nas_ip: str, *,
                session_time: int, in_octets: int, out_octets: int,
                terminate_cause: int = 1, nas_port: int = 0, identifier: int = 3,
                secret: str | None = None) -> bytes:
    body = b"".join([
        _text(ATTR_USER_NAME, username),
        _integer(ATTR_ACCT_STATUS_TYPE, ACCT_STOP),
        _text(ATTR_ACCT_SESSION_ID, session_id),
        _integer(ATTR_ACCT_DELAY_TIME, 0),
        _ipv4(ATTR_NAS_IP_ADDRESS, nas_ip),
        _integer(ATTR_NAS_PORT, nas_port),
        _text(ATTR_CALLING_STATION_ID, mac.replace("-", ":").upper()),
        _ipv4(ATTR_FRAMED_IP_ADDRESS, ip),
        _integer(ATTR_ACCT_AUTHENTIC, 1),
        _integer(ATTR_ACCT_SESSION_TIME, session_time),
        _integer(ATTR_ACCT_INPUT_OCTETS, in_octets),
        _integer(ATTR_ACCT_OUTPUT_OCTETS, out_octets),
        _integer(ATTR_ACCT_TERMINATE_CAUSE, terminate_cause),
    ])
    return encode_accounting_request(identifier, body, secret)


def send(packet: bytes, *, host: str = "127.0.0.1", port: int = 1813, timeout: float = 5.0) -> bytes:
    """Send a request and return the reply, raising on timeout."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(packet, (host, port))
        reply, _ = sock.recvfrom(4096)
    return reply


def reply_code(reply: bytes) -> int:
    return reply[0] if reply else -1


def reply_identifier(reply: bytes) -> int:
    return reply[1] if len(reply) > 1 else -1


def send_lifecycle(username, *, session_id, mac, ip, nas_ip, secret, host="127.0.0.1", port=1813,
                   interim_in=400_000, interim_out=800_000, stop_in=900_000, stop_out=1_800_000,
                   session_time=120):
    """Send Start, Interim-Update and Stop. Yields each stage's label."""
    common = (session_id, username, mac, ip, nas_ip)
    for label, request in (
        ("Start", encode_start(*common, identifier=11, secret=secret)),
        ("Interim-Update", encode_interim(*common, identifier=12, session_time=session_time // 2,
                                          in_octets=interim_in, out_octets=interim_out,
                                          secret=secret)),
        ("Stop", encode_stop(*common, identifier=13, session_time=session_time,
                             in_octets=stop_in, out_octets=stop_out, terminate_cause=1,
                             secret=secret)),
    ):
        reply = send(request, host=host, port=port)
        if reply_code(reply) != CODE_ACCOUNTING_RESPONSE:
            raise RuntimeError(f"{label}: expected Accounting-Response, got {reply_code(reply)}")
        yield label


def _main(argv=None):
    """Standalone sender, so the packets can originate from a registered client.

    FreeRADIUS drops Accounting-Requests from unknown sources, and inside Docker
    only 127.0.0.1 and the router address are registered. Run this where the
    daemon sees one of those, e.g. on the host against the published port.
    """
    import argparse

    parser = argparse.ArgumentParser(description="Send a RADIUS accounting lifecycle.")
    parser.add_argument("--username", required=True, help="voucher code")
    parser.add_argument("--session-id", default=f"chk{uuid.uuid4().hex[:10]}")
    parser.add_argument("--mac", default="AA:BB:CC:DD:EE:FF")
    parser.add_argument("--ip", default="10.5.50.10")
    parser.add_argument("--nas-ip", default="10.66.0.2")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=1813)
    parser.add_argument("--secret", default=os.environ.get("RADIUS_LOCAL_TEST_SECRET")
                                           or os.environ.get("RADIUS_SHARED_SECRET"),
                        help="Shared secret (defaults to RADIUS_LOCAL_TEST_SECRET).")
    args = parser.parse_args(argv)
    if not args.secret:
        parser.error("a shared secret is required (--secret or RADIUS_LOCAL_TEST_SECRET)")

    for label in send_lifecycle(args.username, session_id=args.session_id, mac=args.mac,
                                ip=args.ip, nas_ip=args.nas_ip, secret=args.secret,
                                host=args.host, port=args.port):
        print(f"{label}: Accounting-Response")
    print(f"session-id={args.session_id}")


if __name__ == "__main__":
    _main()
