import hashlib

from django.test import SimpleTestCase

from radius import packet


class EncodingTests(SimpleTestCase):
    def test_header_and_length_are_well_formed(self):
        raw = packet.encode_start("s1", "CODE", "aa-bb-cc-dd-ee-ff", "10.5.50.10", "10.66.0.2")
        code, identifier, length = raw[0], raw[1], int.from_bytes(raw[2:4], "big")
        self.assertEqual(code, packet.CODE_ACCOUNTING_REQUEST)
        self.assertEqual(identifier, 1)
        self.assertEqual(length, len(raw))

    def test_no_trailing_padding_bytes(self):
        # FreeRADIUS rejects a trailing zero as "Invalid attribute 0".
        for raw in (packet.encode_start("s", "C", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2"),
                    packet.encode_interim("s", "C", "aa:bb:cc:dd:ee:ff", "10.5.50.10",
                                          "10.66.0.2", session_time=1, in_octets=1, out_octets=1)):
            self.assertNotEqual(raw[-1], 0, "attributes must end flush, with no pad bytes")

    def test_request_authenticator_is_the_shared_secret_digest(self):
        secret = "s3cr3t"
        raw = packet.encode_start("s1", "CODE", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2",
                                  secret=secret)
        expected = hashlib.md5(raw[:4] + b"\x00" * 16 + raw[20:] + secret.encode()).digest()
        self.assertEqual(raw[4:20], expected)

    def test_wrong_secret_changes_the_authenticator(self):
        args = ("s1", "CODE", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2")
        self.assertNotEqual(
            packet.encode_start(*args, secret="a")[4:20],
            packet.encode_start(*args, secret="b")[4:20],
        )

    def test_without_a_secret_the_authenticator_is_random(self):
        args = ("s1", "CODE", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2")
        self.assertNotEqual(packet.encode_start(*args)[4:20], packet.encode_start(*args)[4:20])

    def test_attribute_types_present(self):
        raw = packet.encode_start("s1", "CODE", "aa-bb-cc-dd-ee-ff", "10.5.50.10", "10.66.0.2")
        types = set()
        index = 20
        while index + 1 < len(raw):
            attr_type = raw[index]
            if attr_type == 0:
                break  # padding to the 4-byte boundary
            types.add(attr_type)
            index += raw[index + 1]
        self.assertEqual(
            types,
            {packet.ATTR_USER_NAME, packet.ATTR_ACCT_STATUS_TYPE, packet.ATTR_ACCT_SESSION_ID,
             packet.ATTR_ACCT_DELAY_TIME, packet.ATTR_NAS_IP_ADDRESS, packet.ATTR_NAS_PORT,
             packet.ATTR_CALLING_STATION_ID, packet.ATTR_FRAMED_IP_ADDRESS,
             packet.ATTR_FRAMED_PROTOCOL, packet.ATTR_ACCT_AUTHENTIC},
        )

    def test_status_types_differ_across_the_lifecycle(self):
        common = ("s1", "CODE", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2")
        self.assertNotEqual(packet.encode_start(*common), packet.encode_interim(
            *common, session_time=1, in_octets=1, out_octets=1))
        self.assertNotEqual(packet.encode_interim(
            *common, session_time=1, in_octets=1, out_octets=1),
            packet.encode_stop(*common, session_time=1, in_octets=1, out_octets=1))

    def test_mac_is_normalised_to_colon_uppercase(self):
        raw = packet.encode_start("s1", "CODE", "aa-bb-cc-dd-ee-ff", "10.5.50.10", "10.66.0.2")
        self.assertIn(b"AA:BB:CC:DD:EE:FF", raw)

    def test_identifiers_default_to_distinct_values(self):
        common = ("s1", "CODE", "aa:bb:cc:dd:ee:ff", "10.5.50.10", "10.66.0.2")
        ids = {packet.encode_start(*common)[1],
               packet.encode_interim(*common, session_time=1, in_octets=1, out_octets=1)[1],
               packet.encode_stop(*common, session_time=1, in_octets=1, out_octets=1)[1]}
        self.assertEqual(len(ids), 3)

    def test_reply_parsing(self):
        self.assertEqual(packet.reply_code(bytes([packet.CODE_ACCOUNTING_RESPONSE, 7])), 5)
        self.assertEqual(packet.reply_identifier(bytes([5, 7])), 7)
        self.assertEqual(packet.reply_code(b""), -1)
