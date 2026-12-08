"""Unit tests for the per-network rate-limiter key normalization (D2).

server-public-launch-hardening › Per-network registration volume caps:

  "All IP-keyed limiters MUST key IPv6 clients by their /64 prefix and
  IPv4 clients by their full address."

Covers ``app.api.rate_limiter.ip_network_key``:

  - IPv4 → the full address (unchanged).
  - IPv6 → the /64 prefix, e.g. ``2001:db8:1:2::/64``, so address rotation
    inside one prefix cannot rotate the limit key.
  - Non-IP-literal inputs (hostnames, ``"unknown"``) pass through
    unchanged.
  - IPv4-mapped IPv6 forms key by their embedded IPv4 address.
"""

import ipaddress

from app.api.rate_limiter import ip_network_key


class TestIpNetworkKeyIPv4:
    def test_full_address_is_the_key(self):
        assert ip_network_key("203.0.113.9") == "203.0.113.9"

    def test_distinct_v4_addresses_get_distinct_keys(self):
        assert ip_network_key("203.0.113.9") != ip_network_key("203.0.113.10")

    def test_non_canonical_ipv4_forms_pass_through(self):
        """Modern ipaddress rejects leading-zero octets as ambiguous, so
        the contract's invalid-literal fallback keeps the raw string."""
        assert ip_network_key("127.000.000.1") == "127.000.000.1"


class TestIpNetworkKeyIPv6:
    def test_reduced_to_slash64_prefix(self):
        assert ip_network_key("2001:db8:1:2::1") == "2001:db8:1:2::/64"

    def test_prefix_idempotent_for_the_network_address_itself(self):
        assert ip_network_key("2001:db8:1:2::") == "2001:db8:1:2::/64"

    def test_loopback_is_the_default_prefix(self):
        assert ip_network_key("::1") == "::/64"

    def test_rotation_inside_one_slash64_shares_one_key(self):
        keys = {ip_network_key(f"2001:db8:1:2::{n}") for n in range(1, 6)}
        assert keys == {"2001:db8:1:2::/64"}

    def test_addresses_in_different_slash64s_differ(self):
        assert ip_network_key("2001:db8:1:2::1") != ip_network_key(
            "2001:db8:1:3::1"
        )

    def test_matches_ipaddress_derivation(self):
        """The key equals what ``ipaddress.ip_network(..., strict=False)``
        itself produces for the /64 (the contract's required mechanism)."""
        net = ipaddress.ip_network("2001:db8:1:2::dead:beef/64", strict=False)
        assert ip_network_key("2001:db8:1:2::dead:beef") == str(net)

    def test_link_local_zone_id_strips_to_prefix(self):
        # Python's ipaddress supports scoped addresses; the /64 is the
        # zone-independent prefix, which is the correct shared bucket.
        assert ip_network_key("fe80::1%eth0") == "fe80::/64"


class TestIpNetworkKeyPassthrough:
    def test_hostname_passes_through_unchanged(self):
        for raw in ("unknown", "testclient", "example.invalid", "not-an-ip"):
            assert ip_network_key(raw) == raw

    def test_malformed_ipv4_like_string_passes_through(self):
        assert ip_network_key("999.999.999.999") == "999.999.999.999"
        assert ip_network_key("1.2.3") == "1.2.3"


class TestIpNetworkKeyMappedV4:
    def test_ipv4_mapped_ipv6_keys_by_embedded_v4(self):
        assert ip_network_key("::ffff:192.0.2.7") == "192.0.2.7"

    def test_mapped_form_does_not_collapse_into_one_v6_bucket(self):
        """Without the unwrap every mapped client would share the single
        ``::ffff:0:0/64`` bucket — two distinct v4 clients must not."""
        assert ip_network_key("::ffff:192.0.2.7") != ip_network_key(
            "::ffff:192.0.2.8"
        )
