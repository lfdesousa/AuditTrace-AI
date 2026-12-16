"""B6 WEB-SEARCH-AUDITED S1 round 2, F1 (security): an IPv4-mapped IPv6 address
(``::ffff:a.b.c.d``) is judged as its embedded IPv4 address by the address rule, for EVERY
refused IPv4 network. The standard library delegates ``is_global`` of a mapped address to
``is_private`` of the IPv4 address, so 100.64/10, 192.0.0/24 and 224/4 slip through it.

Falsifiability: remove the ``ipv4_mapped`` branch of ``resolver.address_refused`` and every
refused-network probe below, and the DNS-answer probe, go RED.
"""

from __future__ import annotations

import ipaddress

import pytest

from audittrace.services.web_search import page_fetcher, resolver
from audittrace.services.web_search.url_target import UrlTarget


def _probes(network: str) -> list[str]:
    """Addresses inside ``network``: first host, the two 192.0.0.x anycast offsets (global
    for the library, refused only by the constant), and the last address."""
    net = ipaddress.ip_network(network)
    base = net.network_address
    picks = [base + 1, base + 9, base + 10, net.broadcast_address]
    return [str(p) for p in picks if p in net]


@pytest.mark.parametrize("network", resolver.REFUSED_IPV4_NETWORKS)
def test_a_mapped_address_of_every_refused_ipv4_network_is_refused(
    network: str,
) -> None:
    probes = _probes(network)
    assert probes
    for plain in probes:
        assert resolver.address_refused(plain) is True, plain
        assert resolver.address_refused(f"::ffff:{plain}") is True, plain


@pytest.mark.parametrize(
    "address",
    [
        "::ffff:100.64.0.1",
        "::ffff:100.127.255.254",
        "::ffff:192.0.0.9",
        "::ffff:192.0.0.10",
        "::ffff:224.0.0.1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_the_named_mapped_probes_are_refused(address: str) -> None:
    assert resolver.address_refused(address) is True


def test_a_mapped_public_address_is_judged_as_the_public_ipv4_it_carries() -> None:
    assert resolver.address_refused("::ffff:93.184.216.34") is False


def test_the_ipv4_translated_network_stays_refused() -> None:
    assert resolver.address_refused("::ffff:0:a00:1") is True
    assert resolver.address_refused("::ffff:0:5db8:d822") is True


@pytest.mark.parametrize("answer", ["::ffff:100.64.0.1", "::ffff:192.0.0.9"])
async def test_a_dns_answer_that_is_a_mapped_refused_address_refuses_the_host(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    async def resolve_host(host: str, port: int) -> list[str]:
        return ["93.184.216.34", answer]

    monkeypatch.setattr(resolver, "resolve_host", resolve_host)
    target = UrlTarget(
        scheme="https", host="pages.example", port=443, request_target="/"
    )
    assert await page_fetcher._validated_address(target) is None


@pytest.mark.parametrize(
    "address",
    [
        "2002:a00:1::1",  # 6to4 of 10.0.0.1
        "2002:5db8:d822::1",  # 6to4 of a public address: still not a global IPv6 range
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "64:ff9b::a00:1",  # NAT64 of 10.0.0.1
        "64:ff9b:1::a00:1",  # local-use NAT64
    ],
)
def test_an_ipv6_address_that_carries_an_ipv4_address_is_refused(address: str) -> None:
    assert resolver.address_refused(address) is True


def test_a_nat64_address_of_a_public_ipv4_address_is_not_refused() -> None:
    assert resolver.address_refused("64:ff9b::5db8:d822") is False
    assert resolver.address_refused("2606:2800:220:1:248:1893:25c8:1946") is False
