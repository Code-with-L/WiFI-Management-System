"""Tests for the RADIUS packet encoder's Access-Request support.

The Message-Authenticator test vector here is not invented: it is a packet
captured from `radclient`, the reference client that ships with FreeRADIUS, by
pointing it at a UDP socket and dumping the bytes it sent. That matters, because
the whole point of the two constructions below is that they have to agree with a
real daemon bit for bit, and an assertion written from the same (wrong)
understanding as the code it tests would have passed while every real login
failed.

Three things were wrong at various points during this work, and each is pinned
here so it cannot come back:

* the Message-Authenticator has to be the **first** attribute, before User-Name;
* its HMAC covers the attributes **as the packet will be sent**; and
* a check that round-trips through the code's own decoder proves nothing, which
  is why the vector below is external.
"""

import hashlib
import struct
import unittest

from radius import packet


class UserPasswordObfuscationTests(unittest.TestCase):
    """RFC 2865 5.2: the password XORed with MD5(auth + password)."""

    def test_short_password_is_padded_to_one_block(self):
        cipher = packet.encode_user_password("ABCD1234", b"\x11" * 16)
        self.assertEqual(len(cipher), 16)

    def test_a_password_over_a_block_uses_one_block_per_sixteen_bytes(self):
        self.assertEqual(
            len(packet.encode_user_password("A" * 17, b"\x22" * 16)), 32)
        self.assertEqual(
            len(packet.encode_user_password("A" * 16, b"\x22" * 16)), 16)

    def test_the_daemon_can_recover_the_password(self):
        """Reverses it the way rlm_pap does, with the stored Cleartext-Password."""
        secret_bearing = "a-real-voucher-code-that-is-longer-than-one-block"
        auth = os_urandom(16)
        cipher = packet.encode_user_password(secret_bearing, auth)
        digest = hashlib.md5(auth + secret_bearing.encode()).digest()
        recovered = bytearray()
        for offset in range(0, len(cipher), 16):
            block = cipher[offset:offset + 16]
            recovered.extend(byte ^ key for byte, key in zip(block, digest))
        # The final block is NUL-padded by design (RFC 2865 5.2), so the recovered
        # plaintext carries trailing zeros that the daemon strips.
        self.assertEqual(bytes(recovered).rstrip(b"\x00"), secret_bearing.encode())

    def test_padding_is_zeros_not_spaces(self):
        auth = os_urandom(16)
        cipher = packet.encode_user_password("ABC", auth)
        digest = hashlib.md5(auth + b"ABC").digest()
        self.assertEqual(bytes(b ^ k for b, k in zip(cipher, digest)),
                         b"ABC" + b"\x00" * 13)


def os_urandom(size):
    import os

    return os.urandom(size)


class MessageAuthenticatorTests(unittest.TestCase):
    # Captured from radclient against a UDP socket, not written from the RFC by
    # hand. secret="dummypass", User-Name="REF24E4BA10".
    SECRET = "dummypass"
    REQUEST_AUTHENTICATOR = bytes.fromhex("253b9f8833ef83872f1b5e4343d98c80")
    EXPECTED_MAC = bytes.fromhex("91bd872f68a684db4def11b2ce41ba74")
    USER_NAME = "REF24E4BA10"
    USER_PASSWORD = bytes.fromhex("e5ece392b311a3e595ae8df1af55b1b7")

    def _captured_attributes_with_zeroed_mac(self):
        return (
            packet._attr(packet.ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16)
            + packet._text(packet.ATTR_USER_NAME, self.USER_NAME)
            + packet._attr(packet.ATTR_USER_PASSWORD, self.USER_PASSWORD)
        )

    def test_reproduces_radclients_mac_exactly(self):
        attributes = self._captured_attributes_with_zeroed_mac()
        self.assertEqual(20 + len(attributes), 69)  # the captured packet length
        got = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR, attributes, self.SECRET
        )
        self.assertEqual(got.hex(), self.EXPECTED_MAC.hex())

    def test_attribute_order_changes_the_mac(self):
        """The bug that cost the most time: the MAC must come first."""
        name = packet._text(packet.ATTR_USER_NAME, self.USER_NAME)
        mac_last = (
            name
            + packet._attr(packet.ATTR_USER_PASSWORD, self.USER_PASSWORD)
            + packet._attr(packet.ATTR_MESSAGE_AUTHENTICATOR, b"\x00" * 16)
        )
        mac_first = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR,
            self._captured_attributes_with_zeroed_mac(), self.SECRET)
        mac_second = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR, mac_last, self.SECRET)
        self.assertNotEqual(mac_first, mac_second)

    def test_the_identifier_is_part_of_the_signature(self):
        attributes = self._captured_attributes_with_zeroed_mac()
        first = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR, attributes, self.SECRET)
        second = packet.message_authenticator(
            1, 23, 69, self.REQUEST_AUTHENTICATOR, attributes, self.SECRET)
        self.assertNotEqual(first, second)

    def test_the_shared_secret_is_part_of_the_signature(self):
        attributes = self._captured_attributes_with_zeroed_mac()
        right = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR, attributes, self.SECRET)
        wrong = packet.message_authenticator(
            1, 22, 69, self.REQUEST_AUTHENTICATOR, attributes, "wrong-secret")
        self.assertNotEqual(right, wrong)


class AccessRequestShapeTests(unittest.TestCase):
    def test_header_length_matches_the_packet(self):
        request = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        self.assertEqual(struct.unpack("!H", request[2:4])[0], len(request))
        self.assertEqual(request[0], packet.CODE_ACCESS_REQUEST)
        self.assertEqual(request[1], 7)

    def test_user_password_is_present_and_obfuscated(self):
        request = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        attributes = packet.parse_attributes(request[20:])
        # Without User-Password the daemon finds the voucher and then rejects it
        # with "No Auth-Type found", because it has nothing to authenticate.
        self.assertIn(packet.ATTR_USER_PASSWORD, attributes)
        # User-Name is the voucher code and is sent in clear, as every router does;
        # User-Password is what must not be readable on the wire.
        self.assertEqual(attributes[packet.ATTR_USER_NAME][0], b"ABC123")
        self.assertNotIn(b"ABC123", attributes[packet.ATTR_USER_PASSWORD][0])

    def test_message_authenticator_is_the_first_attribute(self):
        request = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        parsed = packet.parse_attributes(request[20:])
        self.assertEqual(list(parsed)[0], packet.ATTR_MESSAGE_AUTHENTICATOR)

    def test_the_request_authenticator_is_random_each_time(self):
        first = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        second = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        # A repeating authenticator makes FreeRADIUS drop the request.
        self.assertNotEqual(first[4:20], second[4:20])

    def test_the_two_are_never_identical(self):
        first = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        second = packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")
        self.assertNotEqual(first, second)


class ReplyValidationTests(unittest.TestCase):
    """A reply is only believed once its authenticator checks out."""

    def _request(self):
        return packet.encode_access_request(
            7, "ABC123", "AA:BB:CC:DD:EE:FF", "10.5.50.10", "10.66.0.2", "shared")

    def test_accepts_a_reply_signed_with_the_right_secret(self):
        request = self._request()
        reply = packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 7, request,
            packet._integer(packet.ATTR_SESSION_TIMEOUT, 3600), "shared")
        self.assertTrue(packet.validate_access_reply(reply, request, "shared"))

    def test_rejects_a_reply_signed_with_a_different_secret(self):
        request = self._request()
        reply = packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 7, request,
            packet._integer(packet.ATTR_SESSION_TIMEOUT, 3600), "shared")
        self.assertFalse(packet.validate_access_reply(reply, request, "other"))

    def test_rejects_a_reply_for_a_different_request(self):
        request = self._request()
        reply = packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 99, request, b"", "shared")
        self.assertFalse(packet.validate_access_reply(reply, request, "shared"))

    def test_rejects_a_truncated_reply(self):
        request = self._request()
        reply = packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 7, request, b"", "shared")
        self.assertFalse(packet.validate_access_reply(reply[:10], request, "shared"))

    def test_rejects_a_length_field_that_does_not_match(self):
        request = self._request()
        reply = bytearray(packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 7, request, b"", "shared"))
        reply[2:4] = struct.pack("!H", len(reply) + 4)
        self.assertFalse(packet.validate_access_reply(bytes(reply), request, "shared"))

    def test_reads_the_reply_attributes_a_router_needs(self):
        request = self._request()
        mikrotik = struct.pack("!I", packet.MIKROTIK_VENDOR_ID) + bytes(
            [packet.MIKROTIK_RATE_LIMIT]) + b"1024k/4096k"
        attributes = (
            packet._integer(packet.ATTR_SESSION_TIMEOUT, 3600)
            + packet._integer(packet.ATTR_IDLE_TIMEOUT, 600)
            + packet._attr(packet.ATTR_VENDOR_SPECIFIC, mikrotik)
        )
        reply = packet.build_access_reply(
            packet.CODE_ACCESS_ACCEPT, 7, request, attributes, "shared")
        parsed = packet.parse_attributes(reply[20:])
        self.assertEqual(
            packet.integer_attribute(parsed[packet.ATTR_SESSION_TIMEOUT][0]), 3600)
        self.assertEqual(
            packet.integer_attribute(parsed[packet.ATTR_IDLE_TIMEOUT][0]), 600)
        # The speed limit is the thing a router needs to enforce the package, and
        # it travels inside a Vendor-Specific attribute.
        self.assertEqual(
            packet.mikrotik_rate_limit(parsed), "1024k/4096k")


class ParseAttributesTests(unittest.TestCase):
    def test_a_truncated_attribute_stops_parsing_rather_than_guessing(self):
        blob = packet._text(packet.ATTR_USER_NAME, "bob")
        self.assertEqual(
            packet.parse_attributes(blob[:-2]), {})

    def test_a_zero_length_attribute_stops_parsing(self):
        # Length 0 is malformed, and there is no safe way to find where the next
        # attribute starts, so parsing halts rather than guessing a boundary.
        blob = bytes([1, 0]) + b"\x01\x06bob"
        self.assertEqual(packet.parse_attributes(blob), {})
