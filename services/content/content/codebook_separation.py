"""Author != approver on a codebook pull request (machine-agents design §3.3, WK4; soft separation per Q56).

THE INVARIANT: for every pull request, the identity that approved it and the identity that landed it is not
the identity that opened it or wrote its commits, and `main` moves only by a `land` of a reviewed head.

This module is the pure part both enforcement layers share:

  * the TOOL (`codebook_pr.Pulls.review` / `.land`) refuses, before it writes: an approver or lander that is
    the opener or a commit author of the branch, and an `agent`-kind address without the `reviewer`
    capability. A person's own identity may override the first rule (`allow_self`), and the record then says so.
  * the VERIFIER (`codebook_verify`) re-reads landed records and reports what the tool would have refused.

WHAT THIS CANNOT STOP (stated here because the design asks for it): the check is made by the tool on book
data. A writer holding a seat on the codebook can edit `/git/pulls/<n>.json` or the refs directly, or run
another git client, and none of this fires; the chain gate is the seat and only the seat. The verifier
DETECTS such a write after the fact; it cannot undo it (the remedy is a person revoking the seat and
reverting). `by` in a record is the tool's `who`, not proven against the flip's signer. An address the roster
does not list is treated as a person, so without a roster only the equality rules apply.

A roster is `{address: {"kind": "agent"|"person", "capabilities": ["reviewer", ...], "aliases": [...]}}`
(`aliases`: other labels the same actor commits under, e.g. a git author email; ONLY aliases and the
address itself are matched against commit authors). Keys are normalised (`norm`: stripped, a key address of
any ss58 prefix or hex becomes its public key); a roster with a duplicate, empty or malformed entry is refused
whole. It is INJECTED so the source (the directory's agent_identity records, a file) stays the caller's.
THE OVERRIDE FAILS CLOSED: a person's `allow_self` counts only when a roster lists the actor as a person.
"""
from __future__ import annotations

import json
from typing import Callable, Iterable, Optional

AGENT = "agent"
PERSON = "person"
REVIEWER = "reviewer"
OVERRIDE_SELF = "self"          # the value recorded when a person overrode author != approver

class RosterError(ValueError):
    """A roster that cannot be trusted: refused whole, never half-read."""


def norm(address: str) -> str:
    """One spelling per actor: stripped; a key address (ss58 of any prefix, or hex) becomes its public key;
    anything else (a git email, a test name) is lowercased."""
    s = (address or "").strip()
    try:
        from .directory_machine import address_key, is_key_address
        if is_key_address(s):
            return address_key(s)
    except Exception:  # noqa: BLE001 — no way to decode: fall back to the plain label
        pass
    return s.lower()


class Roster:
    """Who is an agent, and what it may do, keyed by `norm(address)`. Built only by `roster_from_mapping`, which
    refuses duplicates (two spellings of one actor), empty keys and malformed entries."""

    def __init__(self, entries: dict):
        self.entries = entries

    def __call__(self, address: str) -> Optional[dict]:
        return self.entries.get(norm(address))


def roster_from_mapping(mapping: dict) -> Roster:
    if not isinstance(mapping, dict):
        raise RosterError("a roster is a JSON object keyed by address")
    entries: dict = {}
    for key, entry in mapping.items():
        k = norm(key) if isinstance(key, str) else ""
        if not k:
            raise RosterError(f"roster key {key!r} is not an address")
        if k in entries:
            raise RosterError(f"roster lists {key.strip()!r} twice (two spellings of one address)")
        if not isinstance(entry, dict) or entry.get("kind") not in (AGENT, PERSON):
            raise RosterError(f"roster entry for {key!r} needs a kind of 'agent' or 'person'")
        for field in ("capabilities", "aliases"):
            v = entry.get(field, [])
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise RosterError(f"roster entry for {key!r}: {field} must be a list of strings")
        entries[k] = entry
    return Roster(entries)


def roster_from_file(path: str) -> Roster:
    try:
        with open(path) as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise RosterError(f"roster {path}: {e}") from None
    return roster_from_mapping(data)


def standing(roster: Optional[Roster], address: str) -> tuple[str, frozenset, frozenset]:
    """(kind, capabilities, labels) of `address`. Unlisted, or no roster: a person with no capabilities (for the
    equality rules only: see `listed_person` for the override)."""
    entry = roster(address) if roster else None
    if not isinstance(entry, dict):
        return PERSON, frozenset(), frozenset({norm(address)})
    kind = AGENT if entry.get("kind") == AGENT else PERSON
    caps = frozenset(c for c in entry.get("capabilities") or [] if isinstance(c, str))
    aliases = frozenset(norm(a) for a in entry.get("aliases") or [] if isinstance(a, str))
    return kind, caps, aliases | {norm(address)}


def listed_person(roster: Optional[Roster], address: str) -> bool:
    """True only when a roster is present AND lists `address` as a person: the override fails CLOSED, so an
    agent that runs without the roster (or under another spelling) cannot self-review."""
    entry = roster(address) if roster else None
    return isinstance(entry, dict) and entry.get("kind") == PERSON


def labels_of(roster: Optional[Roster], address: str, extra: Iterable[str] = ()) -> frozenset:
    _k, _c, labels = standing(roster, address)
    return frozenset(labels | {norm(e) for e in extra if e})


def agent_lacks_reviewer(roster: Optional[Roster], address: str) -> bool:
    kind, caps, _ = standing(roster, address)
    return kind == AGENT and REVIEWER not in caps


def clash(who_labels: frozenset, opened_by: str, branch_authors: Iterable[str]) -> Optional[str]:
    """Why `who_labels` is the author: 'opened it' / 'wrote commits on its branch', or None."""
    if opened_by and norm(opened_by) in who_labels:
        return "opened it"
    if any(norm(a) in who_labels for a in branch_authors if a):
        return "wrote commits on its branch"
    return None
