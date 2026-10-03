import hashlib
import os
import struct
from unittest import mock

from django.test import SimpleTestCase, TestCase

from radius import disconnect

from .helpers import make_acct, make_voucher

SECRET = b"unit-test-secret"


def make_reply(code, request, secret=SECRET, extra=b""):
    header = struct.pack("!BBH", code, request[1], 20 + len(extra))
    return header + hashlib.md5(header + request[4:20] + extra + secret).digest() + extra


class PacketTests(SimpleTestCase):
    def test_request_authenticator(self):
        pkt = disconnect.build_disconnect_request(7, SECRET, [
            disconnect.encode_attribute(1, b"ABC12345"), disconnect.encode_attribute(44, b"sess")])
        code, ident, length = struct.unpack("!BBH", pkt[:4])
        self.assertEqual((code, ident, length), (40, 7, len(pkt)))
        self.assertEqual(pkt[4:20], hashlib.md5(pkt[:4] + b"\0" * 16 + pkt[20:] + SECRET).digest())

    def test_reply_validation(self):
        pkt = disconnect.build_disconnect_request(9, SECRET, [disconnect.encode_attribute(1, b"U")])
        self.assertEqual(disconnect.parse_reply(make_reply(41, pkt), pkt, SECRET), (41, None))
        nak = make_reply(42, pkt, extra=struct.pack("!BBI", 101, 6, 503))
        self.assertEqual(disconnect.parse_reply(nak, pkt, SECRET), (42, 503))
        with self.assertRaises(ValueError):
            disconnect.parse_reply(make_reply(41, pkt, secret=b"wrong"), pkt, SECRET)

    def test_send_disconnect_ack_and_timeout(self):
        with mock.patch("radius.disconnect.socket.socket") as sock_cls:
            sock = sock_cls.return_value
            sock.recvfrom.side_effect = lambda n: (make_reply(41, sock.sendto.call_args[0][0]), ("10.66.0.2", 3799))
            self.assertEqual(disconnect.send_disconnect("10.66.0.2", 3799, SECRET, "U", "S", 1, 0), ("ack", None))
        import socket as real
        with mock.patch("radius.disconnect.socket.socket") as sock_cls:
            sock_cls.return_value.recvfrom.side_effect = real.timeout()
            self.assertEqual(disconnect.send_disconnect("10.66.0.2", 3799, SECRET, "U", "S", 1, 1), ("timeout", None))
        with mock.patch("radius.disconnect.socket.socket") as sock_cls:
            sock_cls.return_value.sendto.side_effect = OSError("Network is unreachable")
            self.assertEqual(disconnect.send_disconnect("10.66.0.2", 3799, SECRET, "U", "S", 1, 0), ("error", None))


@mock.patch.dict(os.environ, {"RADIUS_SHARED_SECRET": "unit-test-secret"})
class DisconnectUsernamesTests(TestCase):
    def test_sends_one_request_per_open_session(self):
        v = make_voucher()
        make_acct(v.code, session_id="a")
        make_acct(v.code, session_id="b")
        make_acct(v.code, session_id="closed", stop=__import__("django.utils.timezone", fromlist=["now"]).now())
        with mock.patch("radius.disconnect.send_disconnect", return_value=("ack", None)) as send:
            res = disconnect.disconnect_voucher(v)
        self.assertEqual((res.attempted, res.acknowledged, res.failed), (2, 2, 0))
        self.assertEqual(send.call_count, 2)

    def test_router_unreachable_does_not_raise_and_fails_fast(self):
        v = make_voucher()
        make_acct(v.code, session_id="a")
        make_acct(v.code, session_id="b")
        with mock.patch("radius.disconnect.send_disconnect", return_value=("timeout", None)) as send:
            res = disconnect.disconnect_voucher(v.code)
        self.assertEqual((res.acknowledged, res.failed), (0, 2))
        self.assertEqual(send.call_count, 1)  # second session skipped: host marked dead

    def test_session_not_found_counts_as_gone(self):
        v = make_voucher()
        make_acct(v.code)
        with mock.patch("radius.disconnect.send_disconnect", return_value=("nak", 503)):
            res = disconnect.disconnect_voucher(v)
        self.assertEqual((res.already_gone, res.failed), (1, 0))

    @mock.patch.dict(os.environ, {"RADIUS_SHARED_SECRET": "", "RADIUS_COA_SECRET": ""})
    def test_missing_secret_is_reported_not_raised(self):
        v = make_voucher()
        make_acct(v.code)
        res = disconnect.disconnect_voucher(v)
        self.assertEqual(res.failed, 1)
        self.assertTrue(res.errors)
