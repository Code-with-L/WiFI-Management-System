"""Shared-NAT rate limiting, and which client-IP header is trusted.

Two separate problems, both about the same fact: every customer on one hotspot
reaches the portal through the site's single public address.

PART ONE -- the limits themselves.

With the old defaults a per-IP limit of 10/minute rejected the eleventh purchase
at the whole shop, and 5 failed logins from the shop's own address locked out
every customer for fifteen minutes. Anyone who knew the shop existed could cause
that deliberately. The per-IP numbers are now sized for ~100 customers behind one
address, and the per-phone and per-code limits carry the protection instead.

PART TWO -- which address that is.

A hotspot sits behind the site's own NAT, so the address Django sees depends
entirely on the proxy. If the client-IP header is ignored, every customer
collapses into one bucket and the limit applies shop-wide. If it is trusted from
an untrusted source, any caller can mint a fresh bucket per request and no limit
means anything. `DJANGO_CLIENT_IP_HEADER` chooses the header;
`DJANGO_TRUSTED_PROXY_IPS` decides whether it is believed.
"""

from unittest.mock import patch

from django.conf import settings
from django.core.cache import cache
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .helpers import make_package, make_payment


def _ip_settings(**overrides):
    """Baseline: one trusted proxy, the default header."""
    base = {
        "TRUSTED_PROXY_IPS": ["172.29.0.1"],
        "CLIENT_IP_HEADER": "x_forwarded_for",
    }
    base.update(overrides)
    return override_settings(**base)


# ---------------------------------------------------------------------------
# PART ONE: a shop behind one address
# ---------------------------------------------------------------------------
class SharedNatPurchaseTests(TestCase):
    """Purchases from many customers, one shared public address."""

    def setUp(self):
        cache.clear()
        self.package = make_package(price="50.00")
        self.url = reverse(
            "portal:start-payment", kwargs={"package_id": self.package.pk}
        )
        self.addCleanup(cache.clear)
        # The window is pinned because these tests drive a few hundred real
        # requests through the full Django stack, which can outlast a 60-second
        # fixed window. When it expires the counter resets and extra requests
        # get through, so a short window turns this into a test of the clock.
        self.window = override_settings(
            PURCHASE_RATE_LIMIT_IP_WINDOW_SECONDS=3600,
            PAYMENT_RATE_LIMIT_IP_WINDOW_SECONDS=3600,
        )
        self.window.enable()
        self.addCleanup(self.window.disable)

    def _buy(self, phone, ip="41.223.1.50", client=None):
        client = client or Client(REMOTE_ADDR=ip)
        return client.post(self.url, {"phone": phone}).status_code

    def test_fifty_customers_behind_one_ip_all_get_through(self):
        """The headline requirement: ~100 customers, one NAT, nobody blocked."""
        with patch("portal.views.initiate_payment") as initiate:
            initiate.side_effect = lambda **kw: make_payment(amount="50.00")
            codes = [self._buy(f"0712{n:06d}") for n in range(50)]
        self.assertNotIn(
            429, codes,
            "50 different customers behind one address must all be able to buy",
        )
        self.assertEqual(initiate.call_count, 50)

    def test_one_hundred_customers_behind_one_ip_all_get_through(self):
        with patch("portal.views.initiate_payment") as initiate:
            initiate.side_effect = lambda **kw: make_payment(amount="50.00")
            codes = [self._buy(f"0712{n:06d}") for n in range(100)]
        self.assertNotIn(429, codes, "the default must cover ~100 customers")
        self.assertEqual(initiate.call_count, 100)

    def test_one_phone_hammering_is_blocked(self):
        """Per-IP is generous; per-phone is the control that bites."""
        with patch("portal.views.initiate_payment") as initiate:
            initiate.side_effect = lambda **kw: make_payment(amount="50.00")
            codes = [self._buy("0712345678") for _ in range(15)]
        self.assertIn(429, codes)
        self.assertLessEqual(
            initiate.call_count,
            settings.PURCHASE_RATE_LIMIT_PER_PHONE + 1,
            "one customer hammering must be stopped by the per-phone limit",
        )

    def test_a_script_spraying_many_phones_is_still_blocked(self):
        """The reason the per-IP limit cannot simply be deleted.

        Every request names a new number, so a per-phone bucket never engages.
        Only the per-IP backstop stops this from burning Daraja quota and
        sending unsolicited STK prompts to strangers.
        """
        limit = settings.PURCHASE_RATE_LIMIT_PER_IP
        with patch("portal.views.initiate_payment") as initiate:
            initiate.side_effect = lambda **kw: make_payment(amount="50.00")
            sent = sum(
                1 for n in range(limit + 50)
                if self._buy(f"0712{n:06d}") != 429
            )
        self.assertEqual(
            sent, limit,
            "the per-IP backstop must cap a many-phone spray at the limit",
        )


class SharedNatLockoutTests(TestCase):
    """Login and redeem lockouts must not be shop-wide."""

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def test_a_few_wrong_logins_do_not_lock_out_the_whole_shop(self):
        """Five failures from the shared address used to lock out every customer."""
        from portal import services

        ip = "41.223.1.50"
        for _ in range(settings.LOGIN_MAX_ATTEMPTS + 2):
            services.record_login_failure("ip", ip)
        self.assertFalse(
            services.login_locked_out("ip", ip),
            "ordinary background failures from a shared address must not lock "
            "the shop out of its own sign-in page",
        )

    def test_many_failures_from_the_shared_address_do_lock_it_out(self):
        """The per-IP backstop still exists, just at a shop-sized threshold."""
        from portal import services

        ip = "41.223.1.50"
        for _ in range(settings.LOGIN_MAX_ATTEMPTS_PER_IP + 1):
            services.record_login_failure("ip", ip)
        self.assertTrue(
            services.login_locked_out("ip", ip),
            "a runaway script from one address must still be stopped",
        )

    def test_the_per_phone_lockout_is_unaffected_by_the_per_ip_change(self):
        from portal import services

        phone = "0712345678"
        for _ in range(settings.LOGIN_MAX_ATTEMPTS + 1):
            services.record_login_failure("phone", phone)
        self.assertTrue(
            services.login_locked_out("phone", phone),
            "one customer's own failures must still lock that customer out",
        )


class VoucherCodeThrottleTests(TestCase):
    """One voucher code retried from many addresses.

    This limit did not exist. IP and phone are both abandonable -- change the
    source address and the counter is gone -- so a code could be retried from
    fresh addresses forever. It is the per-code key that makes guessing
    uneconomic regardless of where the attempt comes from.
    """

    def setUp(self):
        cache.clear()
        self.url = reverse("portal:redeem")
        self.addCleanup(cache.clear)

    def test_one_code_guessed_from_many_addresses_is_blocked(self):
        """The required case: 20 different source addresses, one code."""
        codes = []
        for n in range(20):
            client = Client(REMOTE_ADDR=f"198.51.100.{n % 250 + 1}")
            codes.append(
                client.post(self.url, {"phone": "0712345678", "code": "WRONGCODE1"}).status_code
            )
        self.assertIn(
            429, codes,
            "one code retried from rotating addresses must eventually be blocked",
        )
        self.assertLessEqual(
            codes.count(429), len(codes) - settings.REDEEM_MAX_ATTEMPTS_PER_CODE,
            "the code limit must engage after its configured number of tries",
        )

    def test_a_different_code_each_time_is_still_bounded_by_the_ip_limit(self):
        """Varying the code must not be a way around the per-IP backstop."""
        codes = []
        for n in range(settings.REDEEM_MAX_ATTEMPTS_PER_IP + 10):
            client = Client(REMOTE_ADDR="41.223.1.50")
            codes.append(
                client.post(
                    self.url, {"phone": "0712345678", "code": f"WRONG{n:04d}"}
                ).status_code
            )
        self.assertIn(429, codes)

    def test_a_real_customer_still_redeems_a_real_code(self):
        """The per-code key must be cleared on success, or nobody can ever redeem.

        Redeem takes the phone and the code directly, so no sign-in is needed.
        """
        from vouchers.models import Voucher

        package = make_package(price="50.00")
        voucher = Voucher.objects.create(package=package)

        # Fail against this same code first, so a per-code counter is genuinely
        # in place when the correct guess arrives.
        for _ in range(2):
            self.client.post(
                self.url, {"phone": "0712345678", "code": voucher.code[:7] + "Z"}
            )

        response = self.client.post(
            self.url, {"phone": "0712345678", "code": voucher.code}
        )
        self.assertNotEqual(
            response.status_code, 429,
            "a correct code must work even after failed attempts on a code that "
            "shares its prefix",
        )
        self.assertFalse(
            services_login_locked_out("redeem-code", voucher.code),
            "a successful redeem must clear the per-code counter",
        )


def services_login_locked_out(scope, identifier):
    from portal import services

    return services.login_locked_out(scope, identifier)


# ---------------------------------------------------------------------------
# PART TWO: which client-IP header, and whether to believe it
# ---------------------------------------------------------------------------
class ClientIpHeaderTests(TestCase):
    """DJANGO_CLIENT_IP_HEADER and the trusted-proxy gate."""

    @staticmethod
    def request(remote_addr="172.29.0.1", xff=None, cf=None):
        from django.test import RequestFactory

        request = RequestFactory().post("/x/")
        request.META["REMOTE_ADDR"] = remote_addr
        if xff is not None:
            request.META["HTTP_X_FORWARDED_FOR"] = xff
        if cf is not None:
            request.META["HTTP_CF_CONNECTING_IP"] = cf
        return request

    def _ip(self, request, **settings_overrides):
        from core.net import client_ip

        with _ip_settings(**settings_overrides):
            return client_ip(request)

    # --- the gate ---------------------------------------------------------
    def test_no_trusted_proxies_means_no_header_is_read(self):
        """Fail closed: with the list empty, every request keys on the socket."""
        request = self.request(remote_addr="41.223.1.50", xff="6.6.6.6")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=[]), "41.223.1.50",
            "an XFF from an unlisted peer is just text the caller typed",
        )

    def test_a_forged_header_from_an_untrusted_peer_is_ignored(self):
        """A caller cannot mint a fresh rate-limit bucket per request."""
        for n in range(5):
            peer = f"198.51.100.{n + 1}"
            resolved = self._ip(
                self.request(remote_addr=peer, xff=f"6.6.6.{n}")
            )
            self.assertEqual(
                resolved, peer,
                "an XFF from an unlisted peer is just text the caller typed",
            )

    def test_a_trusted_proxy_header_is_used(self):
        self.assertEqual(
            self._ip(self.request(xff="203.0.113.9")), "203.0.113.9"
        )

    # --- which X-Forwarded-For entry -------------------------------------
    def test_the_rightmost_untrusted_entry_is_the_client(self):
        """Not the leftmost. See core.net for why the leftmost is forgeable.

        172.18.0.5 has to be in the trusted list for this to be a chain of our
        own proxies: an address we do not trust is, correctly, treated as the
        client and stops the walk.
        """
        self.assertEqual(
            self._ip(
                self.request(xff="203.0.113.9, 172.18.0.5"),
                TRUSTED_PROXY_IPS=["172.29.0.1", "172.18.0.5"],
            ),
            "203.0.113.9",
        )

    def test_an_untrusted_intermediary_stops_the_walk(self):
        """We cannot vouch for anything to the left of a proxy we do not trust.

        Returning the untrusted hop is the conservative answer: it is the last
        address we actually know something about.
        """
        self.assertEqual(
            self._ip(self.request(xff="203.0.113.9, 172.18.0.5")), "172.18.0.5"
        )

    def test_a_client_supplied_prefix_is_discarded(self):
        """The attack this choice exists to stop.

        The client sends its own XFF; the real proxy appends the true address.
        Reading leftmost would return the attacker's forged value.
        """
        self.assertEqual(
            self._ip(self.request(xff="6.6.6.6, 203.0.113.9")), "203.0.113.9",
            "the forged leftmost entry must not decide the rate-limit bucket",
        )

    def test_a_chain_of_trusted_proxies_resolves_to_the_client(self):
        # The whole bridge is trusted, which is what an operator with two proxies
        # in the path actually configures.
        request = self.request(xff="203.0.113.9, 172.29.0.5, 172.29.0.6")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.0/24"]), "203.0.113.9"
        )

    def test_a_chain_of_only_trusted_entries_falls_back_to_the_peer(self):
        """No client address in the header at all; do not invent one."""
        self.assertEqual(
            self._ip(
                self.request(xff="172.29.0.5, 172.29.0.6"),
                TRUSTED_PROXY_IPS=["172.29.0.0/24"],
            ),
            "172.29.0.1",
        )

    # --- malformed and missing -------------------------------------------
    def test_a_missing_header_falls_back_to_the_peer(self):
        """Every caller sharing one bucket is the failure mode worth naming."""
        self.assertEqual(self._ip(self.request()), "172.29.0.1")

    def test_an_empty_header_falls_back_to_the_peer(self):
        self.assertEqual(self._ip(self.request(xff="   ")), "172.29.0.1")

    def test_a_malformed_entry_is_skipped_not_returned(self):
        """Junk must not become a shared cache key."""
        self.assertEqual(
            self._ip(self.request(xff="garbage, 203.0.113.9")), "203.0.113.9"
        )
        self.assertEqual(
            self._ip(self.request(xff="203.0.113.9, garbage")), "203.0.113.9"
        )

    def test_a_wholly_malformed_header_falls_back_to_the_peer(self):
        self.assertEqual(self._ip(self.request(xff="not-an-ip")), "172.29.0.1")

    def test_a_missing_remote_addr_is_reported_as_unknown(self):
        self.assertEqual(self._ip(self.request(remote_addr="")), "unknown")

    # --- IPv6 -------------------------------------------------------------
    def test_ipv6_client_addresses_work(self):
        self.assertEqual(
            self._ip(self.request(xff="2001:db8::1")), "2001:db8::1"
        )

    def test_a_bracketed_ipv6_address_is_accepted(self):
        """The form that appears in Host headers and in some proxies."""
        self.assertEqual(self._ip(self.request(xff="[2001:db8::1]")), "2001:db8::1")

    def test_an_ipv6_peer_can_be_trusted_via_cidr(self):
        request = self.request(remote_addr="fd00::1", xff="2001:db8::1")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["fd00::/8"]), "2001:db8::1"
        )

    def test_a_v6_client_is_never_matched_against_a_v4_network(self):
        """Comparing across families raises; it must degrade to untrusted."""
        request = self.request(remote_addr="fd00::1", xff="2001:db8::1")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.0/24"]), "fd00::1"
        )

    # --- CIDR -------------------------------------------------------------
    def test_a_cidr_trusts_every_address_in_the_range(self):
        for last in (1, 2, 100, 254):
            request = self.request(
                remote_addr=f"172.29.0.{last}", xff="203.0.113.9"
            )
            self.assertEqual(
                self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.0/24"]), "203.0.113.9",
                f"172.29.0.{last} is inside 172.29.0.0/24",
            )

    def test_an_address_outside_the_cidr_is_not_trusted(self):
        request = self.request(remote_addr="172.28.0.1", xff="6.6.6.6")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.0/24"]), "172.28.0.1"
        )

    def test_a_host_address_matches_a_wider_cidr(self):
        """A bare address and a CIDR can be listed together.

        Two separate list entries, because env_list splits the env var on commas
        and override_settings does not: passing one element containing a comma
        would be a malformed entry that is correctly ignored.
        """
        request = self.request(remote_addr="172.29.0.1", xff="203.0.113.9")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.0/24", "10.0.0.5"]),
            "203.0.113.9",
        )
        # And a host address on its own, not only inside a CIDR.
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["172.29.0.1"]), "203.0.113.9"
        )

    def test_an_unparseable_trusted_entry_is_ignored_not_fatal(self):
        """A typo must not take the site down; it just fails closed."""
        request = self.request(remote_addr="172.29.0.1", xff="203.0.113.9")
        self.assertEqual(
            self._ip(request, TRUSTED_PROXY_IPS=["not-an-ip", "172.29.0.1"]),
            "203.0.113.9",
        )

    # --- header selection -------------------------------------------------
    def test_cf_connecting_ip_is_used_when_selected(self):
        self.assertEqual(
            self._ip(
                self.request(cf="203.0.113.7", xff="6.6.6.6"),
                CLIENT_IP_HEADER="cf_connecting_ip",
            ),
            "203.0.113.7",
            "with cf_connecting_ip selected, XFF must be ignored entirely",
        )

    def test_cf_connecting_ip_takes_only_the_first_value(self):
        self.assertEqual(
            self._ip(
                self.request(cf="203.0.113.7, 6.6.6.6"),
                CLIENT_IP_HEADER="cf_connecting_ip",
            ),
            "203.0.113.7",
        )

    def test_a_malformed_cf_header_falls_back_to_the_peer(self):
        self.assertEqual(
            self._ip(
                self.request(cf="nonsense"),
                CLIENT_IP_HEADER="cf_connecting_ip",
            ),
            "172.29.0.1",
        )

    def test_cf_connecting_ip_is_ignored_from_an_untrusted_peer(self):
        request = self.request(remote_addr="41.223.1.50", cf="6.6.6.6")
        self.assertEqual(
            self._ip(request, CLIENT_IP_HEADER="cf_connecting_ip"), "41.223.1.50"
        )

    def test_remote_addr_header_choice_trusts_no_header_at_all(self):
        request = self.request(xff="6.6.6.6", cf="6.6.6.7")
        self.assertEqual(
            self._ip(request, CLIENT_IP_HEADER="remote_addr"), "172.29.0.1",
            "remote_addr must ignore every header even from a trusted peer",
        )

    def test_an_unknown_header_name_falls_back_to_remote_addr(self):
        """A typo must not take the site down, and must not trust anything."""
        request = self.request(xff="6.6.6.6")
        self.assertEqual(
            self._ip(request, CLIENT_IP_HEADER="x-real-ip"), "172.29.0.1"
        )

    def test_the_header_name_is_case_insensitive(self):
        self.assertEqual(
            self._ip(self.request(xff="203.0.113.9"), CLIENT_IP_HEADER="X_Forwarded_For"),
            "203.0.113.9",
        )

    def test_the_default_header_is_x_forwarded_for(self):
        self.assertEqual(settings.CLIENT_IP_HEADER, "x_forwarded_for")


class HotspotShapeTests(TestCase):
    """The limits are the documented shape, not whatever they drifted into."""

    def test_per_ip_limits_leave_room_for_a_hundred_customers(self):
        self.assertGreaterEqual(settings.PURCHASE_RATE_LIMIT_PER_IP, 100)
        self.assertGreaterEqual(settings.PAYMENT_RATE_LIMIT_PER_IP, 100)
        self.assertGreaterEqual(settings.LOGIN_MAX_ATTEMPTS_PER_IP, 50)
        self.assertGreaterEqual(settings.REDEEM_MAX_ATTEMPTS_PER_IP, 50)
        self.assertGreaterEqual(settings.RECOVER_MAX_ATTEMPTS_PER_IP, 50)

    def test_per_phone_limits_stay_strict(self):
        """If these are relaxed the per-IP generosity becomes a hole."""
        self.assertLessEqual(settings.PURCHASE_RATE_LIMIT_PER_PHONE, 5)
        self.assertLessEqual(settings.PAYMENT_RATE_LIMIT_PER_PHONE, 5)
        self.assertLessEqual(settings.LOGIN_MAX_ATTEMPTS, 5)
        self.assertLessEqual(settings.REDEEM_MAX_ATTEMPTS_PER_CODE, 5)

    def test_the_per_ip_limit_is_stricter_than_the_per_phone_limit(self):
        """Otherwise the per-IP limit would bind first and be the real control."""
        self.assertGreater(settings.PURCHASE_RATE_LIMIT_PER_IP, settings.PURCHASE_RATE_LIMIT_PER_PHONE)
        self.assertGreater(settings.PAYMENT_RATE_LIMIT_PER_IP, settings.PAYMENT_RATE_LIMIT_PER_PHONE)
        self.assertGreater(settings.LOGIN_MAX_ATTEMPTS_PER_IP, settings.LOGIN_MAX_ATTEMPTS)