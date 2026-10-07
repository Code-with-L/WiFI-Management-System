"""Minimal RADIUS packet encoder: Accounting-Requests, plus Access-Request.

Used by the live accounting check (`check_radius_accounting`) and by the
`manage.py doctor` radius_access_request check, and covered by unit tests, so
the integration checks need no extra binary in the image.

Only the attributes the hotspot cares about are encoded. Accounting-Requests use
a client-chosen Request Authenticator and need no response validation beyond the
identifier, so no MD5 / Message-Authenticator handling is required there.

Access-Requests are different: the Request Authenticator is random and the
server's Response Authenticator is computed over it and the shared secret. A
reply that does not validate is dropped rather than parsed, because an
unvalidated reply proves only that *something* sent UDP back on that port.
"""

import hashlib
import hmac
import os
import socket
import struct
import uuid

CODE_ACCESS_REQUEST = 1
CODE_ACCESS_ACCEPT = 2
CODE_ACCESS_REJECT = 3
CODE_ACCESS_CHALLENGE = 11
CODE_ACCOUNTING_REQUEST = 4
CODE_ACCOUNTING_RESPONSE = 5

# Attribute types (RFC 2865 / 2866).
ATTR_USER_NAME = 1
ATTR_USER_PASSWORD = 2
ATTR_NAS_IP_ADDRESS = 4
ATTR_NAS_PORT = 5
ATTR_FRAMED_PROTOCOL = 7
ATTR_FRAMED_IP_ADDRESS = 8
ATTR_SESSION_TIMEOUT = 27
ATTR_IDLE_TIMEOUT = 28
ATTR_VENDOR_SPECIFIC = 26
ATTR_MESSAGE_AUTHENTICATOR = 80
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

#: MikroTik's vendor id, as written into radreply and returned to the router.
MIKROTIK_VENDOR_ID = 14988
MIKROTIK_RATE_LIMIT = 1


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


# --- Access-Request (used by the doctor's live radius check) ------------------


def encode_user_password(password: str, request_authenticator: bytes) -> bytes:
    """Hide User-Password the way RFC 2865 5.2 requires.

        User-Password = MD5(Request Authenticator + Password)
                        + c1 + c2 + ... + cn

    where each ci is a 16-byte block of the password XORed with that MD5 digest.
    This is obfuscation, not encryption: it exists so the password is not readable
    on the wire in clear, and it is why the Request Authenticator must be random
    and known to both sides.

    It is also the attribute a real router always sends for a hotspot login, and
    the one the server needs in order to select PAP. Omitting it leaves FreeRADIUS
    with a user and no way to authenticate, which it reports as "No Auth-Type
    found" rather than as a missing attribute.
    """
    raw = password.encode("utf-8")
    digest = hashlib.md5(request_authenticator + raw).digest()
    if not raw:
        return digest
    out = bytearray()
    blocks, tail = divmod(len(raw), 16)
    for index in range(blocks):
        chunk = raw[index * 16:(index + 1) * 16]
        out.extend(byte ^ key for byte, key in zip(chunk, digest))
    if tail:
        # RFC 2865: a short password is padded with NULL bytes to a full block
        # before the XOR, so the server reverses it the same way.
        chunk = raw[blocks * 16:]
        padded = chunk + b"\x00" * (16 - len(chunk))
        out.extend(byte ^ key for byte, key in zip(padded, digest))
    return bytes(out)


def access_request_attributes(username: str, mac: str, ip: str, nas_ip: str,
                              password_key: bytes, nas_port: int = 0) -> bytes:
    """The attributes FreeRADIUS needs to run the same path a router would.

    User-Password is mandatory here, not decorative: it is what makes the server
    choose PAP for the user. Without it the daemon finds the voucher, has nothing
    to check, and rejects with "No Auth-Type found".

    `password_key` is the value User-Password is obfuscated with. Which value that
    is depends on whether the packet carries a Message-Authenticator, so the
    caller passes it in rather than this function deciding.
    """
    return (
        _text(ATTR_USER_NAME, username)
        + _attr(ATTR_USER_PASSWORD, encode_user_password(username, password_key))
        + _ipv4(ATTR_NAS_IP_ADDRESS, nas_ip)
        + _integer(ATTR_NAS_PORT, nas_port)
        + _ipv4(ATTR_FRAMED_IP_ADDRESS, ip)
        + _text(ATTR_CALLED_STATION_ID, mac)
        + _text(ATTR_CALLING_STATION_ID, mac)
    )


def message_authenticator(code: int, identifier: int, length: int,
                          request_authenticator: bytes, attributes: bytes,
                          secret: str) -> bytes:
    """HMAC-MD5 over the request (RFC 3579 3.2).

        Message-Authenticator = HMAC-MD5(Type + Identifier + Length
                                          + Request Authenticator + Attributes)

    `attributes` must already contain the Message-Authenticator attribute with
    its value zeroed, in the position it will occupy in the finished packet. The
    MAC covers the attribute block byte for byte, so the position is part of the
    contract: a MAC computed over the same attributes in a different order does
    not verify, and the daemon drops such a packet without answering. Reference
    clients (radclient, and the MikroTik routers this project targets) put
    Message-Authenticator first, before User-Name, and FreeRADIUS agrees.

    `length` is the length of the finished packet, Message-Authenticator
    included.
    """
    to_sign = (
        struct.pack("!BBH", code, identifier, length)
        + request_authenticator
        + attributes
    )
    return hmac.new(secret.encode("utf-8"), to_sign, hashlib.md5).digest()


def encode_access_request(identifier: int, username: str, mac: str, ip: str,
                          nas_ip: str, secret: str, nas_port: int = 0) -> bytes:
    """Encode an Access-Request the way a router does, with a Message-Authenticator.

    Two steps, because User-Password and Message-Authenticator depend on each
    other (RFC 3579 3.2):

      1. Build the attributes with User-Password obfuscated using the Request
         Authenticator, and compute the Message-Authenticator over that packet
         with its own attribute zeroed.
      2. Rebuild with the real Message-Authenticator in place, obfuscating
         User-Password using that Message-Authenticator as the key.

    Step 2 is the part that is easy to miss. When a packet carries a
    Message-Authenticator, the daemon de-obfuscates User-Password with the
    Message-Authenticator rather than with the Request Authenticator, so a packet
    that is correct after step 1 and never redone is rejected with "Cleartext
    password does not match known good password".
    """
    authenticator = os.urandom(16)

    def attributes(password_key: bytes, mac_value: bytes) -> bytes:
        return (
            _attr(ATTR_MESSAGE_AUTHENTICATOR, mac_value)
            + _text(ATTR_USER_NAME, username)
            + _attr(ATTR_USER_PASSWORD, encode_user_password(username, password_key))
            + _ipv4(ATTR_NAS_IP_ADDRESS, nas_ip)
            + _integer(ATTR_NAS_PORT, nas_port)
            + _ipv4(ATTR_FRAMED_IP_ADDRESS, ip)
            + _text(ATTR_CALLED_STATION_ID, mac)
            + _text(ATTR_CALLING_STATION_ID, mac)
        )

    draft = attributes(authenticator, b"\x00" * 16)
    digest = message_authenticator(
        CODE_ACCESS_REQUEST, identifier, 20 + len(draft), authenticator, draft, secret
    )
    final = attributes(digest, digest)
    header = struct.pack("!BBH", CODE_ACCESS_REQUEST, identifier, 20 + len(final))
    return header + authenticator + final


def build_access_reply(code: int, identifier: int, request: bytes, attributes: bytes,
                       secret: str) -> bytes:
    """Build a correct Access-Accept/Reject, as RFC 2865 3.2.3 specifies.

    Used by the unit tests as a stand-in for the daemon, so the validator is
    tested against an independently computed authenticator rather than against
    itself. The live check still talks to the real FreeRADIUS.

        Response Authenticator =
            MD5(Code + Identifier + Length + Request Authenticator
                + Attributes + Secret)

    Code, Identifier and Length come from the response being built, the Request
    Authenticator from the request being replied to.
    """
    length = 20 + len(attributes)
    # The signed data is Code, Identifier, Length, the *request's* authenticator,
    # the attributes and the secret. The placeholder below is only the space the
    # response authenticator itself will occupy; it is not what gets signed.
    to_sign = (
        struct.pack("!BBH", code, identifier, length)
        + request[4:20]
        + attributes
        + secret.encode("utf-8")
    )
    digest = hashlib.md5(to_sign).digest()
    return struct.pack("!BBH", code, identifier, length) + digest + attributes


def validate_access_reply(reply: bytes, request: bytes, secret: str) -> bool:
    """True when the Response Authenticator matches the request and secret.

    Without this check an Access-Accept means nothing: anything able to write to
    the port can send one, so a doctor that trusted it would report success on a
    shop where the real daemon was not running at all.
    """
    if len(reply) < 20 or len(request) < 20:
        return False
    if reply[0] not in (CODE_ACCESS_ACCEPT, CODE_ACCESS_REJECT, CODE_ACCESS_CHALLENGE):
        return False
    if reply[1] != request[1]:
        return False
    declared = struct.unpack("!H", reply[2:4])[0]
    if declared != len(reply):
        return False
    expected = hashlib.md5(
        bytes([reply[0], reply[1]])
        + struct.pack("!H", len(reply))
        + request[4:20]
        + reply[20:]
        + secret.encode("utf-8")
    ).digest()
    return expected == reply[4:20]


def parse_attributes(blob: bytes) -> dict[int, list[bytes]]:
    """Decode a TLV attribute blob into {type: [values]}, ignoring padding."""
    attributes: dict[int, list[bytes]] = {}
    offset = 0
    while offset + 2 <= len(blob):
        attr_type = blob[offset]
        attr_length = blob[offset + 1]
        if attr_length < 2 or offset + attr_length > len(blob):
            break  # malformed or truncated: stop rather than guess
        attributes.setdefault(attr_type, []).append(blob[offset + 2:offset + attr_length])
        offset += attr_length
    return attributes


def integer_attribute(value: bytes) -> int | None:
    return struct.unpack("!I", value)[0] if len(value) == 4 else None


def ipv4_attribute(value: bytes) -> str | None:
    return socket.inet_ntoa(value) if len(value) == 4 else None


def mikrotik_rate_limit(attributes: dict[int, list[bytes]]) -> str | None:
    """Read Mikrotik-Rate-Limit out of a Vendor-Specific attribute.

    radius.services writes it as a string reply attribute, which FreeRADIUS
    returns inside Vendor-Specific (type 26) carrying vendor id 14988. A router
    that never receives this will not enforce the package's speed limit.
    """
    for raw in attributes.get(ATTR_VENDOR_SPECIFIC, []):
        if len(raw) < 6:
            continue
        vendor_id, vendor_type = struct.unpack("!I", raw[:4])[0], raw[4]
        if vendor_id == MIKROTIK_VENDOR_ID and vendor_type == MIKROTIK_RATE_LIMIT:
            return raw[5:].decode("utf-8", "replace").strip("\x00")
    return None


def access_request(username, *, mac, ip, nas_ip, secret, host="127.0.0.1", port=1812,
                   identifier=41, timeout=5.0):
    """Send one Access-Request and return (code, attributes, validated).

    Returns a dict so the caller never has to guess why a login failed: the code
    distinguishes reject from no-reply, and `validated` distinguishes a real
    FreeRADIUS from a stray UDP packet.
    """
    request = encode_access_request(
        identifier, username, mac, ip, nas_ip, secret
    )
    reply = send(request, host=host, port=port, timeout=timeout)
    code = reply_code(reply)
    validated = validate_access_reply(reply, request, secret)
    attributes = parse_attributes(reply[20:]) if validated else {}
    return {
        "code": code,
        "validated": validated,
        "attributes": attributes,
        "session_timeout": _first_integer(attributes, ATTR_SESSION_TIMEOUT),
        "idle_timeout": _first_integer(attributes, ATTR_IDLE_TIMEOUT),
        "framed_ip": _first_ipv4(attributes, ATTR_FRAMED_IP_ADDRESS),
        "rate_limit": mikrotik_rate_limit(attributes),
    }


def _first_integer(attributes, attr_type):
    values = attributes.get(attr_type)
    return integer_attribute(values[0]) if values else None


def _first_ipv4(attributes, attr_type):
    values = attributes.get(attr_type)
    return ipv4_attribute(values[0]) if values else None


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
