"""Name resolution and the ONE address rule (spec 5.2, ADDENDUM-1 S2, ADDENDUM-2 section 6).

``resolve_host`` is a seam: production resolves through the running loop's resolver (never a
blocking ``socket.getaddrinfo`` in ``async def``). ``address_refused`` is the pure rule the
route asks for EVERY address a name resolves to. The deny list of the fetcher's
NetworkPolicy EQUALS ``REFUSED_IPV4_NETWORKS`` (chart default and rendered ``except``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket

#: IPv4 networks the application refuses outright. Derived from a sweep of the whole IPv4
#: space (ADDENDUM-2 section 6): every address the standard library calls not global, plus
#: multicast, plus the two global anycast addresses of ``192.0.0.0/24`` (a whole network).
REFUSED_IPV4_NETWORKS: tuple[str, ...] = (
    "0.0.0.0/8",
    "10.0.0.0/8",
    "100.64.0.0/10",
    "127.0.0.0/8",
    "169.254.0.0/16",
    "172.16.0.0/12",
    "192.0.0.0/24",
    "192.0.2.0/24",
    "192.168.0.0/16",
    "198.18.0.0/15",
    "198.51.100.0/24",
    "203.0.113.0/24",
    "224.0.0.0/3",
)
_V4_NETWORKS = tuple(ipaddress.ip_network(n) for n in REFUSED_IPV4_NETWORKS)
#: IPv6 networks that carry an IPv4 address the library does not judge (IPv4-compatible,
#: IPv4-translated) or that are local-use NAT64: refused outright.
_V6_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("::/96", "::ffff:0:0:0/96", "64:ff9b:1::/48")
)
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


async def resolve_host(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to (unique, in answer order)."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        host, port, type=socket.SOCK_STREAM
    )
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if address not in addresses:
            addresses.append(address)
    return addresses


def _v4_refused(ip: ipaddress.IPv4Address) -> bool:
    return (
        not ip.is_global
        or ip.is_multicast
        or any(ip in network for network in _V4_NETWORKS)
    )


def address_refused(address: str) -> bool:
    """True when ``address`` must never be contacted. Anything that is not an address is
    refused (fail closed). An IPv6 address carrying an IPv4 address (IPv4-mapped, 6to4,
    Teredo, NAT64) is judged by the same rule on the IPv4 address. The IPv4-mapped case
    is NOT redundant with ``is_global``: the standard library delegates it to
    ``is_private`` of the IPv4 address, which lets 100.64/10, 192.0.0/24 and 224/4 pass."""
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return True
    if isinstance(ip, ipaddress.IPv4Address):
        return _v4_refused(ip)
    # The embedded IPv4 address is judged FIRST and on its own: the rule must not depend on
    # which IPv6 ranges a given Python patch release calls global (the standard library
    # changed that more than once, and delegates IPv4-mapped to the IPv4 rule).
    embedded: list[ipaddress.IPv4Address] = []
    if ip.ipv4_mapped is not None:
        embedded.append(ip.ipv4_mapped)
    if ip.sixtofour is not None:
        embedded.append(ip.sixtofour)
    if ip.teredo is not None:
        embedded.extend(ip.teredo)
    if ip in _NAT64:
        embedded.append(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if any(_v4_refused(v4) for v4 in embedded):
        return True
    return (
        not ip.is_global
        or ip.is_multicast
        or any(ip in network for network in _V6_NETWORKS)
    )
