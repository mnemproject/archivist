"""The A6 migration: today's 1.x `actant` records → the identity model (docs/directory-and-team-roles-plan.md §2,
§6 A6; YIP-0034).

For every 1.x actant at `/actants/<aa>/<address>.yobj` (the old two-character shard), the person is written into
the identity directory BESIDE it — ONE sealed identity document per person (every address, the profile, the
email), the actant pointer (2.0.0) at the person's handle, one address entry per address, and, for a CONFIRMED
email, the email index row. The 1.x records are NOT touched: the concierge still reads them until A7 moves it
to `resolve` / `lookup_email`, flips the book's types and retires them.

    1.x actant                                → identity model
    display_name                              → identity.full_name
    emails[] (confirmed), first usable        → identity.email, email_confirmed True
      else emails_pending[], first usable     → identity.email, email_confirmed False
    status "retired"                          → email kept UNCONFIRMED (a retired record never routes mail, as in
                                                1.x, and never takes a live person's address), person "suspended"
    address + addresses[] (confirmed)         → addresses[] status "active", via "backfill"
    addresses_pending[]                       → addresses[] status "pending"
    principal_book                            → the canonical address's row
    profile fields (role, bio, links, …)      → identity (personal: never in the pointer)
    processing_environments, status, rpc,     → the actant pointer (registration provenance kept as it was)
      registered_at, registered_by, source

Only a CONFIRMED email is a lookup key (content.directory_identity): two records claiming one address, one
confirmed, keep the confirmed owner as the key. What does not fit is FLAGGED, never silently dropped: emails
beyond the one the identity holds, a confirmed email someone else already confirmed, a record that cannot be
read as a person (no genesis, another chain, no address, an address that is not the path's), and a CONFLICT —
a record whose address already heads someone else's identity (a 1.x record listing another person's canonical
address). The REPORT names addresses and handles only — never a name or an email.

IDEMPOTENT: a person already migrated is reported `present` and REFRESHED from the record (the concierge keeps
writing 1.x until A7) — their profile, name, environments and status, plus any address the record gained. A
failed run anchors nothing, so a re-run starts clean.
"""
from __future__ import annotations

import re
from typing import Iterable, Optional

from . import directory_identity as di
from .addresses import normalize_email

LEGACY_ACTANT_RE = re.compile(r"^/actants/[^/]{2}/(5[1-9A-HJ-NP-Za-km-z]{40,50})\.yobj\Z")
_PROFILE = di.PROFILE_FIELDS


def legacy_paths(paths: Iterable[str]) -> list:
    """The 1.x actant record paths among a book's leaf paths (the two-character shard; never the new layout)."""
    return sorted(p for p in paths if LEGACY_ACTANT_RE.match(p))


def _usable(items) -> tuple:
    """(first usable email, how many emails were given)."""
    given = [x for x in (items or []) if isinstance(x, str) and x.strip()]
    return next((x for x in given if di.usable_email(x)), None), len(given)


def _email_of(rec: dict) -> tuple:
    """(email, confirmed, flags) for a 1.x record — retired records never carry a confirmed email."""
    flags = []
    confirmed, n_conf = _usable(rec.get("emails"))
    pending, n_pend = _usable(rec.get("emails_pending"))
    email = confirmed or pending
    total = n_conf + n_pend
    if email is None and total:
        flags.append("no email on record is a single address — none carried")
    elif total > 1:
        flags.append(f"{total - 1} further email(s) not carried (the identity holds one)")
    is_confirmed = bool(confirmed) and rec.get("status") != "retired"
    if confirmed and rec.get("status") == "retired":
        flags.append("retired: its email is kept unconfirmed (never a lookup key)")
    return email, is_confirmed, flags


def _read(path: str, rec: dict, *, genesis: str) -> tuple:
    """(skip reason or None, flags) — whether this record can be read as a person at all."""
    address = rec.get("address")
    if not isinstance(address, str) or not address:
        return "no address on the record", []
    if LEGACY_ACTANT_RE.match(path).group(1) != address:
        return "the record's address is not its path's", []
    if not rec.get("genesis"):
        return "no genesis on the record (the 1.x reader ignores it too)", []
    if rec["genesis"] != genesis:
        return "another chain's record", []
    return None, []


def _rows(rec: dict) -> list:
    rows = []
    for status, addrs in (("active", rec.get("addresses") or []), ("pending", rec.get("addresses_pending") or [])):
        for a in addrs:
            if isinstance(a, str) and a != rec["address"] and di.is_ss58(a):
                rows.append({"address": a, "status": status, "via": "backfill"})
    return rows


def _profile(rec: dict) -> dict:
    out = {k: rec[k] for k in _PROFILE if rec.get(k) not in (None, "", [])}
    if rec.get("status") == "retired":
        out["status"] = "suspended"
    return out


def _actant_fields(rec: dict) -> dict:
    return {k: rec[k] for k in di.ACTANT_EXTRA_FIELDS if rec.get(k) not in (None, "", [])}


def migrate(records: dict, people: di.IdentityDirectory, *, actor: str, now: str, apply: bool = False) -> dict:
    """Migrate `records` (path → 1.x actant dict) into `people`. Returns `{apply, people: [...], counts}`.

    The caller anchors after an apply, PINNED (a concurrent writer must fail the anchor, never be
    overwritten)."""
    out, claimed = [], {}                                # confirmed email (normalized) → the address that took it
    for path in sorted(records):
        rec = records[path]
        entry = {"path": path, "address": rec.get("address"), "flags": []}
        skip, _ = _read(path, rec, genesis=people.genesis)
        if skip:
            out.append({**entry, "outcome": "skip", "flags": [skip]})
            continue
        address = rec["address"]
        email, confirmed, flags = _email_of(rec)
        entry["flags"].extend(flags)
        if rec.get("status") == "retired":
            entry["flags"].append("retired: the person becomes 'suspended' — confirm")
        if not rec.get("display_name"):
            entry["flags"].append("no name on record")
        if email and confirmed:
            key = normalize_email(email)
            if key in claimed:
                entry["flags"].append(f"its confirmed email is already {claimed[key]}'s — kept unconfirmed")
                confirmed = False
            else:
                claimed[key] = address
        entry.update({"addresses": 1 + len(_rows(rec)),
                      "environments": len(rec.get("processing_environments") or []),
                      "email": "confirmed" if (email and confirmed) else ("unconfirmed" if email else "none")})

        known = people.resolve(address)
        if known is not None and known["identity"]["addresses"][0]["address"] != address:
            entry.update({"outcome": "conflict", "handle": known["handle"]})
            entry["flags"].append(f"this address already belongs to {known['handle']}, whose identity it does "
                                  f"not head — resolve by hand; nothing written for this record")
            out.append(entry)
            continue
        if not apply:
            entry.update({"outcome": "present" if known else "migrate",
                          "handle": known["handle"] if known else people.planned_handle(address)})
            out.append(entry)
            continue
        try:
            if known is None:
                entry["handle"] = _create(people, rec, entry, email=email, confirmed=confirmed, actor=actor,
                                          now=now)
                entry["outcome"] = "migrate"
            else:
                entry["handle"] = known["handle"]
                entry["outcome"] = "present"
                _refresh(people, known["handle"], rec, entry, actor=actor, now=now)
        except Exception as exc:  # noqa: BLE001 — named by path and type, never by value
            raise MigrationFailed(f"{path}: {type(exc).__name__}") from None
        out.append(entry)
    counts: dict = {}
    for e in out:
        counts[e["outcome"]] = counts.get(e["outcome"], 0) + 1
    return {"apply": apply, "people": out, "counts": counts}


class MigrationFailed(RuntimeError):
    """A record could not be migrated; the message names its path and the error's type, nothing personal."""


def _create(people: di.IdentityDirectory, rec: dict, entry: dict, *, email: Optional[str], confirmed: bool,
            actor: str, now: str) -> str:
    rows = []
    for r in _rows(rec):
        e = people.address_entry(r["address"])
        if e is not None:
            entry["flags"].append(f"{r['address']} already belongs to someone else — not added")
        else:
            rows.append(r)
    kw = dict(address=rec["address"], actor=actor, now=now, full_name=rec.get("display_name") or None,
              email=email, email_confirmed=confirmed, principal_book=rec.get("principal_book") or None,
              via="backfill", source=rec.get("source") or "backfill", more_addresses=rows,
              profile=_profile(rec), actant_fields=_actant_fields(rec))
    try:
        return people.create(**kw)
    except di.EmailInUse:
        entry["flags"].append("its confirmed email is already another person's — kept unconfirmed")
        return people.create(**{**kw, "email_confirmed": False})


def _refresh(people: di.IdentityDirectory, handle: str, rec: dict, entry: dict, *, actor: str, now: str) -> None:
    """Bring a migrated person up to date with their 1.x record (ONE identity write, when anything changed)."""
    doc = people.identity(handle)
    changes = {}
    want = {**_profile(rec), "full_name": rec.get("display_name") or None}
    for k, v in want.items():
        if v not in (None, "", []) and doc.get(k) != v:
            changes[k] = v
    if changes:
        people.update(handle, actor=actor, now=now, **changes)
        entry["flags"].append(f"refreshed {len(changes)} field(s)")
    have = {a["address"] for a in people.identity(handle)["addresses"]}
    for r in _rows(rec):
        if r["address"] in have:
            continue
        try:
            people.add_address(handle, r["address"], actor=actor, now=now, via="backfill", status=r["status"])
            entry["flags"].append(f"added {r['address']}")
        except di.AlreadyInDirectory:
            entry["flags"].append(f"{r['address']} already belongs to someone else — not added")
    people.set_actant_fields(handle, now=now, processing_environments=rec.get("processing_environments") or [],
                             status=rec.get("status") or "active")
