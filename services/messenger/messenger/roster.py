"""Roster policies — WHO may message on a messenger instance (see docs/messenger-design.md §3).

Membership is not hardcoded: each instance is configured with ONE policy string, resolved to a `Roster`
whose `allows(address) -> bool` the service consults for every send (from AND to). All policies read the
chain live (cached, refreshed on the chain-watch hook), so there is no second ACL to maintain and nothing
is duplicated onto the messages channel.

    open                    anyone with a key — permissionless; reachability = a resolvable enc_key
    channel_actants:<N>     the write-ACL of channel N
    channel_members:<N>     actants ∪ listeners of channel N (reproduces "everyone the custodian approved")
    chain_whitelist         every address admitted on chain (the scribe/whitelist set)
    closed                  no one — the kill switch / default until configured

Chain access is INJECTED (`read_actants` / `read_listeners` / `is_whitelisted`), so tests use fakes and the
live wiring (`app.live_app`) binds the mnembook client.
"""
from __future__ import annotations

import time as _time

from typing import Callable, Optional


class Roster:
    """Base policy. `allows` is the gate; `members` returns the bounded set when knowable (None = unbounded,
    e.g. `open`); `refresh` re-reads the chain (called by the chain-watch hook)."""

    name = "roster"

    def allows(self, address: str) -> bool:  # pragma: no cover - overridden
        raise NotImplementedError

    def members(self) -> Optional[set]:
        return None

    def refresh(self) -> None:
        return None


class OpenRoster(Roster):
    """Anyone with a key. The gate is identity only — reachability is enforced elsewhere (the recipient
    must have a resolvable enc_key to be sealed to)."""

    name = "open"

    def allows(self, address: str) -> bool:
        return bool(address)


class ClosedRoster(Roster):
    """No one. The safe default until an operator configures a real policy, and the kill switch."""

    name = "closed"

    def allows(self, address: str) -> bool:
        return False

    def members(self) -> Optional[set]:
        return set()


class _CachedSetRoster(Roster):
    """A roster backed by a bounded member SET fetched from chain, cached for `ttl` seconds. `refresh`
    (or a cache miss past the ttl) re-fetches."""

    def __init__(self, fetch: Callable[[], set], *, ttl: float = 30.0,
                 now: Callable[[], float] = _time.time):
        self._fetch = fetch
        self._ttl = ttl
        self._now = now
        self._cache: Optional[set] = None
        self._at = 0.0

    def _members(self) -> set:
        t = self._now()
        if self._cache is None or (t - self._at) > self._ttl:
            self._cache = set(self._fetch())
            self._at = t
        return self._cache

    def allows(self, address: str) -> bool:
        return address in self._members()

    def members(self) -> Optional[set]:
        return set(self._members())

    def refresh(self) -> None:
        self._cache = None


class ChannelActantsRoster(_CachedSetRoster):
    name = "channel_actants"

    def __init__(self, channel_id: int, read_actants: Callable[[int], list], **kw):
        super().__init__(lambda: set(read_actants(channel_id)), **kw)
        self.channel_id = channel_id


class ChannelMembersRoster(_CachedSetRoster):
    name = "channel_members"

    def __init__(self, channel_id: int, read_actants: Callable[[int], list],
                 read_listeners: Callable[[int], list], **kw):
        super().__init__(lambda: set(read_actants(channel_id)) | set(read_listeners(channel_id)), **kw)
        self.channel_id = channel_id


class ChainWhitelistRoster(Roster):
    """Every address admitted on chain. The whitelist is unbounded to enumerate, so this queries
    per-address (`is_whitelisted`), memoized briefly to avoid hammering the RPC on a burst."""

    name = "chain_whitelist"

    def __init__(self, is_whitelisted: Callable[[str], bool], *, ttl: float = 30.0,
                 now: Callable[[], float] = _time.time):
        self._is = is_whitelisted
        self._ttl = ttl
        self._now = now
        self._seen: dict = {}   # address -> (allowed, at)

    def allows(self, address: str) -> bool:
        t = self._now()
        hit = self._seen.get(address)
        if hit is None or (t - hit[1]) > self._ttl:
            allowed = bool(self._is(address))
            self._seen[address] = (allowed, t)
            return allowed
        return hit[0]

    def refresh(self) -> None:
        self._seen.clear()


def build_roster(spec: str, *, read_actants: Callable[[int], list],
                 read_listeners: Callable[[int], list],
                 is_whitelisted: Callable[[str], bool],
                 ttl: float = 30.0, now: Callable[[], float] = _time.time) -> Roster:
    """Parse a policy string into a `Roster`, binding the injected chain reads. Raises ValueError on an
    unknown policy (an unconfigured or typo'd spec must fail loud, never silently allow)."""
    spec = (spec or "").strip()
    if spec == "open":
        return OpenRoster()
    if spec == "closed" or not spec:
        return ClosedRoster()
    if spec == "chain_whitelist":
        return ChainWhitelistRoster(is_whitelisted, ttl=ttl, now=now)
    if spec.startswith("channel_actants:"):
        return ChannelActantsRoster(int(spec.split(":", 1)[1]), read_actants, ttl=ttl, now=now)
    if spec.startswith("channel_members:"):
        return ChannelMembersRoster(int(spec.split(":", 1)[1]), read_actants, read_listeners,
                                    ttl=ttl, now=now)
    raise ValueError(f"unknown roster policy {spec!r} — expected open | closed | chain_whitelist | "
                     f"channel_actants:<N> | channel_members:<N>")
