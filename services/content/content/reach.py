"""R5 (arch §6) — reach-tier host ordering: how `hosts_for(book)` is assembled from the tiers.

Reads try **self → LAN → public**. The self tier (the local read-through cache) is handled inside
`ReadThroughCache` before this list. This builds the *remote* order: **LAN peers first** (mDNS-discovered,
low-latency, often the disk/household node), then **public** hosts (`candidate_hosts` over `NodeInfoMap`),
deduped, order-preserving — the host list R2's `ReadThroughCache`, W2's push, and F1's follower all consume.

The mDNS browse/advertise itself is network I/O (a thin zeroconf wrapper, the follow-on); the discovered
LAN peers arrive here as plain host records, so this ordering is pure + unit-testable.
"""
from __future__ import annotations

from typing import Any, Callable


def default_url_of(host: Any) -> str:
    """A host record → its gateway base URL. Accepts a `candidate_hosts` dict (`{ip_address: 'ip:port'}`)
    or a plain URL string."""
    if isinstance(host, str):
        return host.rstrip("/")
    ip = host.get("ip_address") or host.get("url") or ""
    return ip.rstrip("/") if ip.startswith("http") else f"http://{ip}"


def ordered_hosts(public, lan=(), *, url_of: Callable[[Any], str] = default_url_of) -> list:
    """Reach-tier order: LAN peers first, then public, as gateway base URLs, deduped + order-preserving.
    A host present in both tiers keeps its earlier (LAN) position."""
    out: list = []
    seen: set = set()
    for host in list(lan) + list(public):
        url = url_of(host)
        if url and url not in seen:
            seen.add(url)
            out.append(url)
    return out
