"""`deliver_seated_keys` — deliver-on-seat (O17 K1): a seated address gets the book key.

O17 keeps only the chain's seats: an address is an ACTANT of a channel (read and write) or a LISTENER (read). With
runtime 108 a namespace's actants govern every channel below it and seat themselves or others on a book just in
time. A seat is not a key, though: a sealed book's content is readable only with its content key, and that key has
to reach the newly seated address. K1 decided the custodian's hand delivers it: to any address the chain shows
seated on the book that does not already hold a grant for it.

K2 keeps the seal as the index's and the room's rule (on chain it is advisory: a governor above a sealed namespace
can seat itself below it). So an address that is an actant of a namespace ABOVE a sealed namespace S, and holds no
seat on S itself, gets NO key for a book below S, even when the chain shows it seated there; it is reported as
`withheld_below_seal` with S named, for the reconcile and a human to look at.

Only CONTENT books get keys: an active `book_registration` in the ledger, placed in a namespace, role `repo` or
`volume`. Request books, principal books, the directory, ledgers and the keyring escrow home are in the keyring
and have seats too, but their keys are not this tool's to hand out.

DECIDED 2026-12-08: this is NO LONGER run on a timer. The custodian loop and arann do not call it; keys travel ON
REQUEST (`request_keys`, below). `deliver_seated_keys` stays as a MANUAL bulk tool for the custodian (seeding a new
archive, or catching up an archive whose seats were made before requests existed).

`request_keys` is the on-request lane (O17 K1, amended): a seated address files a `request_keys` request for a book
(or for every content book of a namespace it is seated on); the hand reads the CHAIN at request time and delivers
the key sealed to that address's own encryption key, or refuses with the reason. The checks: the address is NOW an
actant or listener of the book's channel (a seat removed before the request gets no key), it belongs to an ACTIVE
identity (a person's address that is not revoked or rotated, an active machine address of an active person, an
active agent whose chain resolves), and no seal withholds the book from it (seals stay advisory, K2). A delivered
key is never taken back.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Iterable, Optional

from ..registry import tool

_log = logging.getLogger(__name__)

DEFAULT_LIMIT = 50


def reads_channel(value: Any) -> Optional[int]:
    from .reads import _ns_channel  # noqa: PLC0415
    return _ns_channel(value)


def _mnembook(stack: Any) -> Any:
    return getattr(stack, "mnembook", None)


def _keyring_books(stack: Any) -> list:
    """Every book whose content key the custodian's keyring maps explicitly (sorted, so paging is stable).
    A single-key ring's catch-all default names no book, so it contributes none."""
    ring = getattr(stack, "keyring", None)
    if ring is None or not hasattr(ring, "book_uuids"):
        return []
    return sorted(str(b) for b in ring.book_uuids())


def _book_keyed(stack: Any, book_uuid: str) -> bool:
    """Does the custodian's keyring hold `book_uuid`'s content key? The probe governance runs
    (`key_for` raises KeyError on a per-book ring when unmapped). Any failure counts as not keyed."""
    try:
        (stack.keyring.key_for(book_uuid) if getattr(stack, "keyring", None) is not None
         else stack.key_for(book_uuid))
    except Exception:  # noqa: BLE001 — an unprobeable ring is not a key we can deliver
        return False
    return True


def _hand_addresses(ctx: Any) -> set:
    """The addresses this hand signs as: the custodian (and sudo) key and any configurator keys it holds. They
    hold the keyring itself, so they are reported as `already`, never delivered to."""
    out = set()
    for s in (getattr(ctx, "signer", None), getattr(ctx, "sudo_signer", None)):
        a = getattr(s, "ss58_address", None)
        if a:
            out.add(str(a))
    out.update(str(a) for a in (getattr(ctx, "signers", None) or {}))
    return out


def _grant_reader(has_grant: Optional[Callable], deliver: Optional[Callable]) -> Optional[Callable]:
    """The "does this address already hold a grant for this book?" read. An explicit `has_grant` wins; else the
    one beside the injected deliverer (`KeyDeliverer.has_grant`, when `deliver` is its bound `try_deliver`, which
    is what mnem-cloud and arann inject); else None, and every seated address is reported `unknown`."""
    if has_grant is not None:
        return has_grant
    owner = getattr(deliver, "__self__", None)
    reader = getattr(owner, "has_grant", None)
    return reader if callable(reader) else None


CONTENT_ROLES = ("repo", "volume")
NOT_CONTENT = "not a content book"
ESCROW_HOME = "the keyring escrow home: its key opens every escrowed key and is never delivered"

#: THE ONE PLACE a `request_keys` refusal is classified. Every refusal carries a stable `code`; the value says whether
#: it is FINAL (waiting can never make it succeed: the autoapprover rejects the request with the reason) or may
#: RECOVER (a directory fix, a ledger catching up, a custodian's judgment: the request stays pending for the
#: custodian). Unknown codes are NOT final. Do not decide finality anywhere else.
REFUSAL_FINAL: dict = {
    # the requester's identity (identity_refusal)
    "identity_revoked": True,         # the address is revoked or rotated, or its person revoked
    "machine_retired": True,          # the address belongs to a retired machine (or was retired on its machine)
    "identity_pending": False,        # the address is not active YET
    "identity_suspended": False,      # a person suspended can be reinstated
    "identity_unlisted": False,       # the directory may list it later; or the agent record/person is not found
    "agent_chain_unresolved": False,  # a reporting chain can be repaired
    "machine_claimed_twice": False,   # two persons claim the address: the custodian sorts it out
    # per book / per namespace
    "no_seat": True,                  # holds no seat on the book now (a seat removed before the request)
    "no_seat_in_namespace": False,    # no seated book SEEN below a namespace: one the ledger lacks may exist
    "agent_namespace_actant": True,   # an agent asked for keys while seated as an actant of a namespace above
    "sealed": False,                  # a seal advisory: the custodian can still decide by hand
    "escrow_home": False,             # never delivered, but the custodian may judge
    "not_content": False,             # the ledger may not list the book yet
    "not_a_namespace": False,         # the ledger may not list the namespace yet
}


def refusal_is_final(code: Optional[str]) -> bool:
    """True only for a code `REFUSAL_FINAL` marks final."""
    return REFUSAL_FINAL.get(code or "", False) is True


def _status_code(status: Any) -> str:
    s = str(status)
    return "identity_revoked" if s in ("revoked", "rotated") else (
        "identity_suspended" if s == "suspended" else "identity_pending")


def _content_books(ctx: Any, *, inventory_book_uuid: Optional[str], inventory_channel: Any) -> tuple:
    """`({book_uuid: registration}, routed_or_None)`: the books the LEDGER registers as ACTIVE content books,
    placed in a namespace (a `book_registration` with a `namespace_channel`) with role `repo` or `volume` (no
    role counts as `volume`, as `reads._book_role` has it). Only these get keys. Request books, principal
    books, the directory, ledgers and the escrow home are in the keyring too, and the chain seats requesters
    and operators on them, but deliver-on-seat is for content: their keys travel by their own lanes."""
    from . import reads  # noqa: PLC0415 — the shared ledger resolution (coords, estate config, stack default)
    _stack, inv, routed, _stamp = reads._ledger(ctx, "deliver_seated_keys", inventory_book_uuid=inventory_book_uuid,
                                                inventory_channel=inventory_channel)
    if routed:
        return {}, routed
    try:
        regs = list(inv.list_book_registrations())
    except Exception as exc:  # noqa: BLE001 — a ledger that cannot be listed routes the call, never escapes
        return {}, reads._routed("deliver_seated_keys", f"the ledger's book registrations could not be listed: "
                                                        f"{type(exc).__name__}: {exc}")
    out: dict = {}
    for r in regs:
        # `status` is the REGISTRATION's (active | retired | pooled). The book's archive state is `lifecycle`
        # (R3), which is deliberately NOT read here: archiving changes no ACL (O10), so an archived book's
        # seated addresses still get its key.
        if r.get("status", "active") != "active" or not r.get("book_uuid"):
            continue
        if reads._ns_channel(r.get("namespace_channel")) in (None, 0):   # 0 is the unset sentinel, not a channel
            continue
        if (r.get("role") or "volume") not in CONTENT_ROLES:
            continue
        out[str(r["book_uuid"])] = r
    return out, None


def _escrow_home(raw: Any) -> tuple:
    """`(home_book_uuid | None, error | None)`. Resolved from the stack itself (`escrow_home_book`): None when
    escrow is off. A stack that cannot answer, or an answer that raises, is an error, and the caller refuses
    the whole call rather than risk handing out the key that opens every escrowed key."""
    fn = getattr(raw, "escrow_home_book", None)
    if not callable(fn):
        return None, "the stack offers no escrow_home_book read, so the keyring escrow home cannot be excluded"
    try:
        home = fn()
    except Exception as exc:  # noqa: BLE001
        return None, f"the keyring escrow home could not be resolved: {type(exc).__name__}: {exc}"
    return (str(home) if home else None), None


def _read_book(mb: Any, book_uuid: str) -> dict:
    """Every chain read one book needs, made BEFORE anything is delivered. Returns
    `{channel_id, seated: [addr], withheld: {addr: seal}}` or raises (the book is then `unreadable`).

    Seated = the channel's actants and listeners. For each SEALED ancestor namespace S of the channel (nearest
    first): an address seated on the book that is an actant of a namespace above S and holds no seat (actant or
    listener) on S itself is withheld, naming the nearest such S."""
    cid = mb.channel_for_book(book_uuid)
    if cid in (None, 0):
        raise LookupError("the book is not bound to a channel on this chain")
    cid = int(cid)
    actants = [str(a) for a in (mb.channel_actants(cid) or [])]
    listeners = [str(a) for a in (mb.channel_listeners(cid) or [])]
    seated: list = []
    for a in actants + listeners:
        if a not in seated:
            seated.append(a)
    if not callable(getattr(mb, "namespace_ancestors", None)):
        # without the walk the seals above the book cannot be read, and "no ancestors" would hand a governor
        # above a seal the key: fail closed
        raise LookupError("the chain client offers no namespace_ancestors read, so the seals above the book "
                          "cannot be checked")
    ancestors = [int(c) for c in mb.namespace_ancestors(cid)]
    withheld: dict = {}
    for i, ns in enumerate(ancestors):
        if not mb.is_sealed(ns):
            continue
        on_seal = {str(a) for a in (mb.channel_actants(ns) or [])} | {str(a) for a in (mb.channel_listeners(ns) or [])}
        above: set = set()
        for up in ancestors[i + 1:]:
            above |= {str(a) for a in (mb.channel_actants(up) or [])}
        for a in seated:
            if a not in withheld and a in above and a not in on_seal:
                withheld[a] = ns
    return {"channel_id": cid, "seated": seated, "withheld": withheld}


@tool("deliver_seated_keys")
def deliver_seated_keys(ctx: Any, *, deployment: Optional[dict] = None, books: Optional[Iterable[str]] = None,
                        dry_run: bool = False, deliver: Optional[Callable[[str, str], bool]] = None,
                        has_grant: Optional[Callable[[str, str], Optional[bool]]] = None,
                        limit: int = DEFAULT_LIMIT, after: Optional[str] = None,
                        inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """Deliver each book's content key to every address the chain shows seated on it (actant or listener) that
    does not already hold a grant for it: deliver-on-seat, O17 K1.

    Params:
      - `books`     : book uuids to look at. Omitted → every book whose content key the custodian's keyring
                      holds. A listed book the keyring does not hold is reported `unreadable`.
      - `limit`     : at most this many books per call (default 50). Books are taken in sorted uuid order
                      (the explicit `books` list too, deduplicated), so with `after` (the last book uuid of
                      the previous page, returned as `next_after`) a loop pages through either.
      - `inventory_book_uuid` / `inventory_channel`: the ch1 LEDGER (`reads._ledger`: these coords, else the
                      hand's estate config, else the stack's own inventory). ONLY a book the ledger registers
                      as an active content book (a `book_registration` with a `namespace_channel`, role
                      `repo` or `volume`) gets keys. A keyring run pages over those books only (the rest are
                      counted in `not_content`); in a given `books` list every other book is reported
                      `skipped: "not a content book"`. A ledger that cannot be read routes the whole call.
      - `dry_run`   : read everything, deliver nothing; `delivered` lists what WOULD be delivered.
      - `deliver`   : the `deliver(book_uuid, address) -> bool` KEY-delivery seam (`KeyDeliverer.try_deliver`),
                      which mnem-cloud's hand injects BY NAME into every tool that declares it. It is the same
                      seam, with the same signature, as `create_book` / `grant_book` take, so injecting it here
                      is correct (see the NOTE in `governance.respond_to_request` on why a seam with another
                      signature must never be named `deliver`). False = deferred (no verified principal or
                      enc_key); a raise is reported for that address and the others continue.
      - `has_grant` : `has_grant(book_uuid, address) -> True | False | None`, the "already holds it" read. When
                      omitted it is the `has_grant` beside the injected deliverer (`KeyDeliverer.has_grant`:
                      a grant for this book, sealed to the address's verified enc key, filed in its principal
                      book). None, or no reader at all, makes the address `unknown`: never delivered blindly
                      twice, never skipped silently.
      - `deployment`: optional coordinates; `custodian_principal_book` is skipped when given. The keyring
                      escrow home is ALSO resolved from the stack (`escrow_home_book`) and skipped; when it
                      cannot be resolved the whole call is routed.

    A book's ledger registration must name a usable channel, and the chain's binding must agree with it: a
    `channel_id` that is not a channel — an empty string `""` included — makes the book `unreadable`, as a channel
    that disagrees with the chain does. Only a registration with NO `channel_id` at all is checked against the
    chain's binding alone.

    The K2 rule: when the book's channel sits below a SEALED namespace S, an address that is an actant of a
    namespace above S and holds no seat on S itself gets no key (`withheld_below_seal`, S named). Any seal,
    ancestor or seat read that fails makes the book `unreadable`, and nothing is delivered for it.

    Order: all of a page's reads first, then the deliveries one by one.

    NEVER REMOVES ANYTHING. A seat removed later does not take back a key already delivered: the address keeps
    the content key it was sealed. Taking access away for good means rotating the book's key, which is not
    this tool.

    Returns `{tool, status, reason?, books: [{book_uuid, channel_id, delivered, deferred, already,
    withheld_below_seal: [{address, seal}], unknown, failed?: [{address, error}], unreadable?, skipped?}],
    next_after?, not_content?}`. `not_content` (keyring runs only) counts the keyring books the ledger does
    not list as content, which are neither paged nor reported. It counts them across the WHOLE keyring, not
    just this page: every page of one run reports the same number.
    `status` is "planned" on a dry run, "routed" when no book could be read, else "done"."""
    raw = getattr(ctx.stack, "raw", ctx.stack)
    out: dict = {"tool": "deliver_seated_keys", "dry_run": bool(dry_run), "books": []}
    mb = _mnembook(raw)
    if mb is None:
        out.update(status="routed", reason="no chain client on the stack: nothing could be read")
        return out
    limit = max(1, int(limit))
    home, home_error = _escrow_home(raw)
    if home_error:
        out.update(status="routed", reason=f"{home_error}: refusing to deliver anything")
        return out
    skip = ({str((deployment or {}).get("custodian_principal_book") or ""), home or ""}) - {""}
    content, ledger_routed = _content_books(ctx, inventory_book_uuid=inventory_book_uuid,
                                            inventory_channel=inventory_channel)
    if ledger_routed:
        out.update(status="routed", reason=f"the ledger could not be read, so no book can be told to be a "
                                           f"content book: {ledger_routed.get('reason')}")
        return out

    # one order for both sources, so `after` / `next_after` page the same way over the keyring or a given list.
    # Over the keyring, only the books the ledger lists as content are paged (the escrow home too, should it be
    # listed, so it is reported): request, principal, directory and ledger books would otherwise fill pages
    # with `skipped` rows. They are counted in `not_content`. A given list is reported book by book.
    if books is None:
        held = _keyring_books(raw)
        source = [b for b in held if b in content]
        out["not_content"] = len(held) - len(source)
    else:
        source = sorted({str(b) for b in books})
    candidates = list(source)
    if after:
        candidates = [b for b in candidates if b > str(after)]
    page = candidates[:limit]
    if len(candidates) > limit:
        out["next_after"] = page[-1]

    reader = _grant_reader(has_grant, deliver)
    hand = _hand_addresses(ctx)

    # 1 · READS: every book's seats, seals and grants, before any delivery
    plans: list = []
    for bk in page:
        row: dict = {"book_uuid": bk, "channel_id": None, "delivered": [], "deferred": [], "already": [],
                     "withheld_below_seal": [], "unknown": []}
        if bk in skip:
            row["skipped"] = ESCROW_HOME
            out["books"].append(row)
            continue
        if bk not in content:
            row["skipped"] = NOT_CONTENT
            out["books"].append(row)
            continue
        if not _book_keyed(raw, bk):
            row["unreadable"] = "the custodian's keyring holds no content key for this book"
            out["books"].append(row)
            continue
        try:
            seen = _read_book(mb, bk)
        except Exception as exc:  # noqa: BLE001 — never deliver on a failed read
            row["unreadable"] = f"chain read failed: {type(exc).__name__}: {exc}"
            out["books"].append(row)
            continue
        raw_ch = content[bk].get("channel_id")
        reg_ch = reads_channel(raw_ch)
        if raw_ch is not None and reg_ch is None:
            row["unreadable"] = (f"the ledger's registration names channel {raw_ch!r}, which is not a channel, so "
                                 f"it cannot be checked against the chain's binding")
            out["books"].append(row)
            continue
        if reg_ch is not None and reg_ch != seen["channel_id"]:
            row["unreadable"] = (f"the ledger registers this book on channel {reg_ch} but the chain binds it to "
                                 f"channel {seen['channel_id']}")
            out["books"].append(row)
            continue
        row["channel_id"] = seen["channel_id"]
        todo: list = []
        for a in seen["seated"]:
            if a in seen["withheld"]:
                row["withheld_below_seal"].append({"address": a, "seal": seen["withheld"][a]})
                continue
            if a in hand:
                row["already"].append(a)
                continue
            if reader is None:
                row["unknown"].append(a)
                continue
            try:
                held = reader(bk, a)
            except Exception:  # noqa: BLE001 — a grant read that fails is unknown, never "no grant"
                _log.warning("could not read whether %s holds a grant for %s", a, bk, exc_info=True)
                held = None
            if held is True:
                row["already"].append(a)
            elif held is False:
                todo.append(a)
            else:
                row["unknown"].append(a)
        out["books"].append(row)
        plans.append((row, todo))

    # 2 · DELIVERIES, one by one. The seats were read ONCE, above. A seat removed between that read and its
    # delivery still gets the key: consistent with the rule that a removed seat never takes a key back (the
    # next wake does not deliver to it again, and nothing here would have taken the key back anyway).
    for row, todo in plans:
        for a in todo:
            if dry_run:
                row["delivered"].append(a)
                continue
            if deliver is None:
                row["deferred"].append(a)
                continue
            try:
                ok = bool(deliver(row["book_uuid"], a))
            except Exception as exc:  # noqa: BLE001 — reported for this address; the others continue
                row.setdefault("failed", []).append({"address": a, "error": f"{type(exc).__name__}: {exc}"})
                continue
            (row["delivered"] if ok else row["deferred"]).append(a)

    readable = [r for r in out["books"] if "unreadable" not in r]
    if out["books"] and not readable:
        out.update(status="routed", reason="no book could be read: " + "; ".join(
            f"{r['book_uuid']}: {r['unreadable']}" for r in out["books"]))
    elif not out["books"]:
        out["status"] = "planned" if dry_run else "done"
        out["reason"] = "no books to look at"
    else:
        out["status"] = "planned" if dry_run else "done"
        if deliver is None and not dry_run and any(r["deferred"] for r in readable):
            out["reason"] = "no key deliverer wired: every delivery was deferred"
    return out


# ---- request_keys: a seated address asks for a book's key (O17 K1, decided 2026-12-08) ----------------------------

#: the most content books one namespace-scope request answers (a namespace's books beyond it are asked for again,
#: or by the custodian's bulk tool)
REQUEST_KEYS_MAX_BOOKS = 200


def _same(a: Any, b: Any) -> bool:
    if a == b:
        return True
    try:
        from content.directory_machine import address_key  # noqa: PLC0415
        return address_key(a) == address_key(b)
    except Exception:  # noqa: BLE001 — not comparable: not the same
        return False


def _holds(addresses: Iterable[Any], who: Any) -> bool:
    return any(_same(a, who) for a in addresses)


def _open_directory(ctx: Any, deployment: dict, requester: str, db: Any = None) -> tuple:
    """`(people, records)`: the identity directory over the deployment's directory book and its machine and agent
    records for `requester`. A seam: tests swap it. Raises when the directory cannot be read. `db`: a directory book the
    caller already holds LOADED (a lane answering many asks in one cycle opens it once)."""
    from content import directory_identity as di  # noqa: PLC0415
    from content import directory_machine as dm  # noqa: PLC0415

    from .machines import directory_book  # noqa: PLC0415
    raw = getattr(ctx.stack, "raw", ctx.stack)
    db = db if db is not None else directory_book(raw, deployment)
    people = di.IdentityDirectory(di.databook_transport(db, signer=ctx.signer), key=db.key,
                                  genesis=deployment["genesis"], deployment=deployment["deployment_name"])
    return people, list(dm.directory_records(db, addresses=[requester]))


def identity_refusal(people: Any, records: list, address: str) -> tuple:
    """`(refusal_or_None, kind)` for `address` (see `identity_refusal_coded` for the refusal's `REFUSAL_FINAL` code); `kind` is "agent", "machine" or "person" ("" when refused before it
    is known). Whose address is it, and is that someone ACTIVE NOW?

      * an agent (any `agent_identity` record claims it): its reporting chain must resolve (every link active, on an
        active machine of one person) and its person must be active;
      * an address of a machine: the machine and the address must be active, and the machine's person active;
      * otherwise a person's own address in the identity directory: the address row `active` (not `pending`,
        `revoked` or `rotated`) and the person `active` (not `suspended` or `revoked`).

    An address the directory does not list gets nothing. `people.resolve(...)` is the identity directory's read."""
    why, kind, _code = identity_refusal_coded(people, records, address)
    return why, kind


def identity_refusal_coded(people: Any, records: list, address: str) -> tuple:
    """`(refusal_or_None, kind, code_or_None)`: `identity_refusal` with the refusal's `REFUSAL_FINAL` code."""
    from content import directory_machine as dm  # noqa: PLC0415
    recs = [r for r in records or () if isinstance(r, dict)]

    def person_refusal(person: Any, label: str) -> Optional[tuple]:
        who = people.resolve(person) if isinstance(person, str) else None
        if who is None:
            return f"{label} {person!r} is not a person this directory lists", "identity_unlisted"
        if who["status"] != "active":
            return f"{label} {person} has an address that is {who['status']}, not active", _status_code(who["status"])
        if who["identity"].get("status", "active") != "active":
            return (f"{label} {person} is {who['identity']['status']}, not active",
                    _status_code(who["identity"]["status"]))
        return None

    def row_refusal() -> Optional[tuple]:
        """A machine or agent address may ALSO have a row in the identity directory (`revoke_access` marks it there):
        a row that is not active refuses it, whatever its machine or agent record still says."""
        row = people.resolve(address)
        if row is not None and row["status"] != "active":
            return f"{address} is {row['status']} in the identity directory, not active", _status_code(row["status"])
        return None

    if any(r.get("ytype") == dm.AGENT_IDENTITY_YTYPE and _same(r.get("address"), address) for r in recs):
        gone = row_refusal()
        if gone:
            return gone[0], "agent", gone[1]
        try:
            chain = dm.resolve_chain(recs, address)
        except dm.ChainError as exc:
            return (f"{address} is an agent whose reporting chain does not resolve ({exc})", "agent",
                    "agent_chain_unresolved")
        why = person_refusal(chain.person, "the agent's person")
        return (why[0], "agent", why[1]) if why else (None, "agent", None)
    machines = [r for r in recs if r.get("ytype") == dm.MACHINE_YTYPE
                and _holds(dm.machine_addresses_of(r), address)]
    if machines:
        live = [m for m in machines if m.get("status") == "active"
                and _holds(dm.machine_addresses_of(m, active_only=True), address)]
        if not live:
            return (f"{address} is an address of a retired machine (or retired on its machine)", "machine",
                    "machine_retired")
        gone = row_refusal()
        if gone:
            return gone[0], "machine", gone[1]
        persons = {str(m.get("person")) for m in live}
        if len(persons) != 1:
            return f"{address} is claimed by more than one person's machine", "machine", "machine_claimed_twice"
        why = person_refusal(live[0].get("person"), "the machine's person")
        return (why[0], "machine", why[1]) if why else (None, "machine", None)
    who = people.resolve(address)
    if who is None:
        return f"{address} is not an address of any identity in this directory", "", "identity_unlisted"
    if who["status"] != "active":
        return f"{address} is {who['status']}, not active", "person", _status_code(who["status"])
    if who["identity"].get("status", "active") != "active":
        return (f"{address}'s person is {who['identity']['status']}, not active", "person",
                _status_code(who["identity"]["status"]))
    return None, "person", None


def _namespace_books(ctx: Any, path: str, content: dict, mb: Any, *, inventory_book_uuid: Any,
                     inventory_channel: Any, requester: Optional[str] = None) -> tuple:
    """`([book_uuid], error_or_None, unread)`: `unread` counts books whose chain read failed (they are not offered, so
    nothing about them is final). The content books at or below the namespace `path`, from the ledger's
    namespace registrations and the chain's ancestor walk (never the registration's own claim of a parent)."""
    from . import reads  # noqa: PLC0415
    _stack, inv, routed, _stamp = reads._ledger(ctx, "request_keys", inventory_book_uuid=inventory_book_uuid,
                                                inventory_channel=inventory_channel)
    if routed:
        return [], routed.get("reason"), 0
    try:
        found = [n for n in inv.list_namespace_registrations() if n.get("path") == path]
    except Exception as exc:  # noqa: BLE001
        return [], f"the ledger's namespaces could not be listed ({type(exc).__name__})", 0
    ns = reads._ns_channel(found[0].get("channel_id")) if len(found) == 1 else None
    if ns in (None, 0):
        return [], f"{path!r} is not a namespace this custodian's ledger lists", 0
    out: list = []
    unread = 0
    for bk in sorted(content):
        try:
            cid = mb.channel_for_book(bk)
            if cid not in (None, 0) and ns in [int(c) for c in mb.namespace_ancestors(int(cid))]:
                # only books the requester is seated on NOW are named (a book it has no seat on is not listed back
                # to it, nor counted against the cap)
                if requester is None or _holds([*(mb.channel_actants(int(cid)) or []),
                                                *(mb.channel_listeners(int(cid)) or [])], requester):
                    out.append(bk)
        except Exception:  # noqa: BLE001 — a book whose chain binding cannot be read is not offered
            unread += 1
    return out, None, unread


@tool("request_keys")
def request_keys(ctx: Any, *, requester: str, scope: str = "book", book_uuid: Optional[str] = None,
                 path: Optional[str] = None, deployment: Optional[dict] = None,
                 deliver: Optional[Callable[[str, str], bool]] = None,
                 has_grant: Optional[Callable[[str, str], Optional[bool]]] = None, dry_run: bool = False,
                 inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None) -> dict:
    """Deliver a book's content key to `requester` because they ASKED (a `request_keys` request): the chain is read
    NOW, and the key is sealed to the requester's own encryption key and filed in their own principal book.

    Params:
      - `requester` : the address that filed (and signed) the request, bound to the filing by the caller. The key is
                      sealed to THIS address, so a request is filed from the address that holds the seat.
      - `scope`     : "book" (`book_uuid`) or "namespace" (`path`: every content book at or below it, at most
                      `REQUEST_KEYS_MAX_BOOKS`, that the requester is seated on).
      - `deployment`: REQUIRED `{genesis, deployment_name, directory_databook: {uuid, channel}}`: the identity
                      directory says whose address it is and whether that someone is active. Without it nothing is
                      delivered (`routed`).
      - `deliver` / `has_grant` / `dry_run` / `inventory_*`: as `deliver_seated_keys`.

    Per book, in order (the first that fails is the answer for that book): it is an ACTIVE CONTENT book of the
    ledger and the custodian holds its key; the chain binds it to the channel the ledger registers; the requester is
    an actant or listener of that channel NOW (a seat removed before the request gets no key); no seal withholds it
    (K2: `withheld_below_seal`: a governor above a sealed namespace with no seat on the seal gets none); an agent is
    never an actant of a namespace above the book (Q2). Before any book: the requester's identity is ACTIVE
    (`identity_refusal`). A key already held is reported `already`; a delivery the deliverer defers (no verified
    principal or encryption key) is `deferred` and left to the custodian.

    NEVER REMOVES ANYTHING: a delivered key is not taken back when a seat later goes; taking access away for good is
    rotating the book's key, which is not this tool.

    Returns `{tool, status, reason, requester, scope, books: [{book_uuid, outcome, reason?}]}`; `outcome` is
    `delivered` | `already` | `refused` | `deferred` | `failed`. `status`: "delivered" (at least one book now
    delivered or already held), "refused" (every book refused, or the identity did not pass; `code` / `final` say whether it can recover; see
    `REFUSAL_FINAL`), rows may carry a `code`,
    "routed" (nothing could be decided or delivered: the custodian looks), "planned" (dry run)."""
    out: dict = {"tool": "request_keys", "requester": requester, "scope": scope, "dry_run": bool(dry_run),
                 "books": []}

    def routed(reason: str) -> dict:
        out.update(status="routed", reason=reason)
        return out

    def refused(reason: str, code: str) -> dict:
        out.update(status="refused", reason=reason, code=code, final=refusal_is_final(code))
        return out

    if scope not in ("book", "namespace") or not isinstance(requester, str) or not requester:
        return routed("request_keys needs a requester and scope 'book' or 'namespace'")
    asked = book_uuid if scope == "book" else path
    if not isinstance(asked, str) or not asked:
        return routed(f"request_keys scope {scope!r} needs {'book_uuid' if scope == 'book' else 'path'}")
    raw = getattr(ctx.stack, "raw", ctx.stack)
    mb = _mnembook(raw)
    if mb is None:
        return routed("no chain client on the stack: nothing could be read")
    if not isinstance(deployment, dict) or not deployment.get("directory_databook") \
            or not deployment.get("genesis") or not deployment.get("deployment_name"):
        return routed("no identity directory is named for this request, so whose address it is cannot be read: "
                      "the custodian decides")
    try:
        people, records = _open_directory(ctx, deployment, requester)
        why, kind, why_code = identity_refusal_coded(people, records, requester)
    except Exception as exc:  # noqa: BLE001 — a directory that cannot be read delivers nothing
        return routed(f"the identity directory could not be read ({type(exc).__name__}): nothing was delivered")
    if why:
        return refused(f"{why}; no key was delivered", why_code)
    home, home_error = _escrow_home(raw)
    if home_error:
        return routed(f"{home_error}: refusing to deliver anything")
    skip = ({str((deployment or {}).get("custodian_principal_book") or ""), home or ""}) - {""}
    content, ledger_routed = _content_books(ctx, inventory_book_uuid=inventory_book_uuid,
                                            inventory_channel=inventory_channel)
    if ledger_routed:
        return routed(f"the ledger could not be read, so no book can be told to be a content book: "
                      f"{ledger_routed.get('reason')}")
    if scope == "book":
        wanted = [asked]
    else:
        wanted, err, unread = _namespace_books(ctx, asked, content, mb, inventory_book_uuid=inventory_book_uuid,
                                       inventory_channel=inventory_channel, requester=requester)
        if unread:
            out["unread"] = unread
        if err:
            return refused(err, "not_a_namespace") if "not a namespace" in err else routed(err)
        if len(wanted) > REQUEST_KEYS_MAX_BOOKS:
            out["truncated"] = len(wanted)
            wanted = wanted[:REQUEST_KEYS_MAX_BOOKS]
        if not wanted:
            # NOT final: a book the ledger does not list yet, or one whose chain read failed, is invisible here
            return refused(f"no content book below {asked!r} that this address holds a seat on; no key was "
                           f"delivered", "no_seat_in_namespace")
    reader = _grant_reader(has_grant, deliver)
    hand = _hand_addresses(ctx)

    def row(bk: str, outcome: str, reason: Optional[str] = None, code: Optional[str] = None) -> None:
        r = {"book_uuid": bk, "outcome": outcome}
        if reason:
            r["reason"] = reason
        if code:
            r["code"] = code
        out["books"].append(r)

    for bk in wanted:
        if bk in skip:
            row(bk, "refused", ESCROW_HOME, "escrow_home")
            continue
        if bk not in content:
            row(bk, "refused", NOT_CONTENT, "not_content")
            continue
        if not _book_keyed(raw, bk):
            row(bk, "failed", "the custodian's keyring holds no content key for this book")
            continue
        try:
            seen = _read_book(mb, bk)
        except Exception as exc:  # noqa: BLE001 — never deliver on a failed read
            row(bk, "failed", f"chain read failed ({type(exc).__name__})")
            continue
        raw_ch = content[bk].get("channel_id")
        reg_ch = reads_channel(raw_ch)
        if raw_ch is not None and (reg_ch is None or reg_ch != seen["channel_id"]):
            row(bk, "failed", "the ledger's channel for this book is not the chain's")
            continue
        if not _holds(seen["seated"], requester):
            row(bk, "refused", f"{requester} holds no seat on this book now (a seat removed before the request "
                               f"gets no key)", "no_seat")
            continue
        sealed_from = next((s for a, s in seen["withheld"].items() if _same(a, requester)), None)
        if sealed_from is not None:
            row(bk, "refused", f"{requester} holds no seat on the sealed namespace {sealed_from} above this book "
                               f"(seals stay advisory on chain; the custodian can still decide by hand)", "sealed")
            continue
        if kind == "agent":
            try:
                above = {str(a) for c in mb.namespace_ancestors(seen["channel_id"])
                         for a in (mb.channel_actants(int(c)) or [])}
            except Exception as exc:  # noqa: BLE001
                row(bk, "failed", f"the namespace seats above the book could not be read ({type(exc).__name__})")
                continue
            if _holds(above, requester):
                row(bk, "refused", f"{requester} is an agent seated as an actant of a namespace above this "
                                   f"book; an agent is never one", "agent_namespace_actant")
                continue
        if _holds(hand, requester):
            row(bk, "already", "the custodian's own hand")
            continue
        if reader is not None:
            try:
                held = reader(bk, requester)
            except Exception:  # noqa: BLE001 — unread is not "none"
                _log.warning("could not read whether %s holds a grant for %s", requester, bk, exc_info=True)
                held = None
            if held is True:
                row(bk, "already", "a grant for this book is already on file for this address")
                continue
        if dry_run:
            row(bk, "delivered", "would deliver")
            continue
        if deliver is None:
            row(bk, "deferred", "no key deliverer is wired")
            continue
        try:
            ok = bool(deliver(bk, requester))
        except Exception as exc:  # noqa: BLE001
            row(bk, "failed", f"delivery errored ({type(exc).__name__})")
            continue
        if ok:
            row(bk, "delivered")
        else:
            row(bk, "deferred", "no verified principal book or encryption key for this address yet")

    outcomes = {r["outcome"] for r in out["books"]}
    if dry_run:
        out["status"] = "planned"
        out["reason"] = "dry run: nothing delivered"
    elif outcomes & {"delivered", "already"} and not outcomes & {"failed", "deferred"}:
        out["status"] = "delivered"
        out["reason"] = "; ".join(f"{r['book_uuid']}: {r['outcome']}" + (f" ({r['reason']})" if r.get("reason") else "")
                                  for r in out["books"])
    elif outcomes <= {"refused"}:
        out["status"] = "refused"
        out["reason"] = "; ".join(f"{r['book_uuid']}: {r.get('reason')}" for r in out["books"])
        # a namespace answer is final only if nothing was left out: no truncation, no book whose read failed
        out["final"] = (all(refusal_is_final(r.get("code")) for r in out["books"])
                        and not out.get("truncated") and not out.get("unread"))
    else:
        # nothing decided, or SOME books are left (failed / deferred): the custodian looks; the per-book outcomes
        # on the answer say which books were delivered already
        out["status"] = "routed"
        out["reason"] = "; ".join(f"{r['book_uuid']}: {r['outcome']} ({r.get('reason')})" for r in out["books"]
                                  if r["outcome"] not in ("delivered", "already"))
    return out
