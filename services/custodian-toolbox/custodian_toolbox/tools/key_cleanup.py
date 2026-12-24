"""The cleanup command, custodian side (docs/actants-and-invites-design.md §3 "The cleanup command (Q12), specified";
§10 row C). The format is `content.key_cleanup`; the Reading Room obeys it (row D).

WHO SENDS ONE. Only the custodian's own acts, from this toolbox's tool paths:

* `revoke_access` (one address, the custodian's revoke; `retire_machine` goes through it for each address);
* `revoke_person` (every address of a person);
* `remove_from_namespace` (here: a person's machines, or one machine, off ONE namespace);
* `expire_seat` (tools/seat_terms.py: the seat-expiry sweep, ending a seat whose term the custodian confirmed),
  which removes through `remove_from_namespace`.

Each sends ONE command per removed address once that address is fully off, naming the books it no longer reaches
through every seat a custodian's removal took and no command has named yet. The decision rests on the END STATE,
not on what one run removed: a run that removes some seats and stops (`failed`) records the channels it removed in
the address's CARRY (`/cleanup/removed/<aa>/<address_key>.json`), and the run that finishes it (`done`, even one
that removes nothing more) sends the command for the carry plus its own removals, then clears what it named. A removed
channel the chain read shows as still reached STAYS in the carry only when the seat that reaches it is itself on a
removed channel: that read may answer from before the removal. One reached through a seat nobody removed (its own, on a
book below, or on a channel above) is dropped: losing that seat some other way must not have its keys wiped, and a
custodian who later removes it names everything below it. A seat given back by hand takes its channels out of the carry
(`forget_regranted`). NEVER from a request (`remove_address` uses the revocation core, which sends none), never from
the autoapprover (it dispatches no removal), and never from a retire filed by the person's own machine: a thief
holding one machine can take the person's other machines off, but cannot have their keys wiped.

WHICH BOOKS. The canonical book of every channel the address was just removed from, and of every channel below one
of those (its parent chain reaches it: a namespace's books). Never the custodian's ch1 and never the address's own
principal book (the command and its answer live there). The room's check 4 (the chain, read then, shows no seat
that still reaches the book) is what makes a book it still reaches through another seat safe to name.

THE SEQUENCE. A per-address ledger in the directory book, `/cleanup/<aa>/<address_key>/<seq:06d>.json` (sealed with
the directory book's key): the next command's seq is one more than the highest there. The command is RECORDED
FIRST (`delivered: false`, under a pinned anchor), then delivered, then marked delivered and the carry cleared. A
ledger that moved before the record is read again, and if it keeps moving nothing is sent (the carry is kept); a delivery that fails leaves the
entry `undelivered` (its seq is spent, the carry kept, a re-run sends the next seq); a delivered command is never
missing from the ledger, so its seq and `command_id` are never reused.

THE DELIVERY. A PUBLIC `key_cleanup` leaf in the removed address's own principal book at
`/cleanup/<YYYY-MM>/<DD>/<command_id>.yobj`, the signed command sealed to the address's VERIFIED enc_key
(`content.keydelivery.deliverable_enc_key`): the correspondence lane's spine (`_open_principal_book` -> gate -> seal
-> file PUBLIC -> anchor), with its own folder. `content.message.file_message` (which §3 names) is the messenger's
single book where members hold no seat, so it cannot reach a principal book; the principal-book lane is the one the
room's mailbox reads.

THE ANSWER. The machine files a signed `key_cleanup_done` at `/cleanup/done/<command_id>.yobj` in the same book.
`key_cleanup_status` reads every command the ledger holds for an address and its answer: an unanswered one whose
expiry has passed is flagged "cleanup not confirmed" (the custodian may rotate the book's key, Q18).

Nothing here reads or prints key material: the command names book ids only, and its signature is made through the
hand's signer."""
from __future__ import annotations

import json
from typing import Any, Callable, Iterable, Optional

from ..registry import tool
from .onboarding import SETTLE_TRIES, AnchorRaised, ConcurrentChange, _now_iso, _open_loaded, _open_settled, _pinned_anchor

LEDGER_FOLDER = "/cleanup"
#: `deliver(command) -> bool`: file the signed command into the target's principal book.
Deliverer = Callable[[dict], bool]


def _raw(stack: Any) -> Any:
    stack = getattr(stack, "raw", stack)
    return stack() if callable(stack) else stack


def _sign(signer: Any, message: bytes) -> str:
    """The hand's sr25519 signature over `message`, as hex. A seam: tests swap it."""
    sig = signer.sign(message)
    if isinstance(sig, (bytes, bytearray)):
        return bytes(sig).hex()
    s = str(sig)
    return s[2:] if s.startswith("0x") else s


def _verifier() -> Any:
    from content.reqauth import sr25519_verifier  # noqa: PLC0415
    return sr25519_verifier


def _cleanup_deliverer(ctx: Any) -> Deliverer:
    """`deliver(cmd) -> bool`: seal `cmd` to the target's VERIFIED principal record (v2 to its PQ-seed hybrid key,
    never v1 when it carries one) and file it PUBLIC into the target's own principal book, then anchor. False
    (nothing filed) when there is no principal book, no verified enc_key, a refused seal, or the write fails. A
    seam: tests swap it."""
    from bootstrap.correspondence_delivery import _open_principal_book  # noqa: PLC0415
    from content import key_cleanup as kc  # noqa: PLC0415
    from content.keydelivery import deliverable_enc_key  # noqa: PLC0415

    stack = _raw(ctx.stack)
    verify = _verifier()

    def deliver(cmd: dict) -> bool:
        try:
            book, principal = _open_principal_book(stack, cmd["target"])
            if book is None:
                return False
            enc = deliverable_enc_key(principal, cmd["target"], verify=verify)
            if not enc:
                return False
            leaf = kc.envelope(cmd, principal)   # the verified record: v2 to a PQ-native target, never v1
            book.define_type(kc.KEY_CLEANUP_TYPE_DOC, signer=ctx.signer)
            book.file_record(leaf, kc.command_path(cmd["issued_at"], cmd["command_id"]), signer=ctx.signer,
                             ytype=kc.KEY_CLEANUP_YTYPE, public=True)
            book.anchor(signer=ctx.signer, committed_at=cmd["issued_at"])
            return True
        except Exception:  # noqa: BLE001 — undelivered; the caller says so
            return False
    return deliver


def _answer_reader(ctx: Any) -> Callable[[str, str], Optional[dict]]:
    """`read(target, command_id) -> done | None`: the answer the target filed in its own principal book, raw (its
    signature is checked by `content.key_cleanup.cleanup_status`). A seam: tests swap it."""
    from bootstrap.correspondence_delivery import _open_principal_book  # noqa: PLC0415
    from content import key_cleanup as kc  # noqa: PLC0415

    stack = _raw(ctx.stack)

    def read(target: str, command_id: str) -> Optional[dict]:
        try:
            book, _p = _open_principal_book(stack, target)
            if book is None:
                return None
            return json.loads(book.read_public(kc.done_path(command_id)))
        except Exception:  # noqa: BLE001 — no answer readable
            return None
    return read


# ---- which books ---------------------------------------------------------------------------------------------

def books_reached(mb: Any, removed_channels: Iterable[int], *, exclude: Iterable[int] = ()) -> list:
    """`[(channel, book_uuid)]`: every removed channel and every channel below one (its parent chain reaches a
    removed channel), less `exclude`. Reads each channel's parent once."""
    from content.book_id import book_uuid  # noqa: PLC0415

    removed = {int(c) for c in removed_channels}
    if not removed:
        return []
    skip = {int(c) for c in exclude if c}
    genesis = mb.genesis_hash()
    parent: dict = {}

    def up(c: int) -> Optional[int]:
        if c not in parent:
            p = mb.channel_parent(c)
            parent[c] = int(p) if p else None
        return parent[c]

    total = int(mb.total_channels() or 0)
    out = set()
    for c in set(range(1, total + 1)) | removed:
        seen, cur = set(), c
        while cur is not None and cur not in seen:
            if cur in removed:
                out.add(c)
                break
            seen.add(cur)
            cur = up(cur)
    return [(c, book_uuid(genesis, c)) for c in sorted(out - skip)]


def _without_reached(mb: Any, address: str, books: list) -> tuple:
    """`(books less every one `address` still reaches, {channel reached: the channel whose seat reaches it})`: it reaches a book
    by a seat on the book's own channel or on any channel above it. The room refuses a command WHOLE when it names one
    such book (reading room, cleanup check 5). Raises when the chain cannot be read."""
    from .revocation import _seats  # noqa: PLC0415
    seated: dict = {}
    parent: dict = {}

    def reached(c: int) -> Optional[int]:
        seen, cur = set(), c
        while cur and cur not in seen:
            seen.add(cur)
            if cur not in seated:
                seated[cur] = bool(_seats(mb, address, [cur]))
            if seated[cur]:
                return cur
            if cur not in parent:
                parent[cur] = int(mb.channel_parent(cur) or 0)
            cur = parent[cur]
        return None
    by = {int(c): reached(int(c)) for c, _u in books}
    return [(c, u) for c, u in books if by[int(c)] is None], {c: s for c, s in by.items() if s is not None}


def _excluded(mb: Any, address: str, deployment: dict) -> set:
    """The channels a command never names: the custodian's ch1 and the address's own principal book."""
    return {deployment.get("custodian_principal_channel"), mb.principal_channel_of(address)}


def _waiting(mb: Any, db: Any, address: str, deployment: dict) -> tuple:
    """`(carried channels a run now would send a command for, carried channels the address still reaches)`. Raises when
    the carry or the chain cannot be read."""
    carried = carry(db, address)
    if not carried:
        return [], []
    every = books_reached(mb, carried, exclude=_excluded(mb, address, deployment))
    free = {c for c, _u in _without_reached(mb, address, every)[0]}
    mine = [c for c, _u in every if c in set(carried)]          # less the excluded ones: no command is owed for those
    return [c for c in mine if c in free], [c for c in mine if c not in free]


# ---- the ledger ----------------------------------------------------------------------------------------------

def _ledger_folder(address: str) -> str:
    from content.directory_machine import address_key  # noqa: PLC0415
    key = str(address_key(address)).lower()
    key = key[2:] if key.startswith("0x") else key
    return f"{LEDGER_FOLDER}/{key[:2]}/{key}"


def _ledger_paths(db: Any, address: str) -> list:
    """`[(seq, path)]` of every command recorded for `address`, oldest first, from the leaf names alone."""
    folder = _ledger_folder(address) + "/"
    names = [(p[len(folder):], p) for p in db.leaf_map() if p.startswith(folder)]
    return sorted((int(n[:-len(".json")]), p) for n, p in names if n.endswith(".json") and n[:-len(".json")].isdigit())


def ledger_entries(db: Any, address: str) -> list:
    """Every ledger entry for `address`, `{command, delivered}`, oldest first (one that is not an entry is skipped; one
    that cannot be read raises)."""
    out = []
    for _seq, path in _ledger_paths(db, address):
        raw = db.retrieve(path)
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if isinstance(entry, dict) and isinstance(entry.get("command"), dict):
            out.append(entry)
    return out


def ledger(db: Any, address: str) -> list:
    """Every command DELIVERED to `address`, oldest first."""
    return [e["command"] for e in ledger_entries(db, address) if e.get("delivered")]


def _carry_path(address: str) -> str:
    from content.directory_machine import address_key  # noqa: PLC0415
    key = str(address_key(address)).lower()
    key = key[2:] if key.startswith("0x") else key
    return f"{LEDGER_FOLDER}/removed/{key[:2]}/{key}.json"


def carry(db: Any, address: str) -> list:
    """The channels a custodian's removal took from `address` that no delivered cleanup command has named yet. Empty
    only when there is no such leaf: one that cannot be read raises, or the next write would drop its channels."""
    path = _carry_path(address)
    if not db.has_path(path):
        return []
    return sorted({int(c) for c in json.loads(db.retrieve(path)).get("channels") or ()})


def _write_carry(db: Any, address: str, channels: Iterable[int], signer: Any) -> None:
    db.file_leaf(_carry_path(address), json.dumps({"address": address, "channels": sorted({int(c) for c in channels})},
                                                  sort_keys=True).encode(), signer=signer)


def note_removed(ctx: Any, *, address: str, removed_channels: Iterable[int], deployment: dict,
                 now: Optional[str] = None) -> dict:
    """Record in `address`'s carry the channels a custodian's removal took in a run that did NOT finish, so the run
    that does sends the command for them. INTERNAL (the same callers as `issue_key_cleanup`). Never raises."""
    now = now or _now_iso()
    chans = {int(c) for c in removed_channels}
    if not chans:
        return {"address": address, "status": "nothing_noted"}
    try:
        db, root = _directory(_raw(ctx.stack), deployment)
        have = set(carry(db, address))
        if chans <= have:
            return {"address": address, "status": "noted", "channels": len(have)}
        _write_carry(db, address, have | chans, ctx.signer)
        _pinned_anchor(db, root, signer=ctx.signer, now=now)
        return {"address": address, "status": "noted", "channels": len(have | chans),
                "reason": "the address is not fully off yet: the command is sent when a re-run finishes"}
    except Exception as exc:  # noqa: BLE001 — the removal stands; said so
        return {"address": address, "status": "failed",
                "reason": f"the removed channels could not be recorded ({type(exc).__name__}): when the address is "
                          f"fully off, send its command with remove_from_namespace or flag it by hand"}


def forget_regranted(ctx: Any, *, address: str, channels: Iterable[int], deployment: dict,
                     now: Optional[str] = None) -> Optional[str]:
    """Take `channels`, just given back to `address` by hand, and every channel below them out of its carry: they are its
    own again, so losing them later some other way must not have their keys wiped. None when done (or there was
    nothing), else why not. Never raises."""
    try:
        back = [int(c) for c in channels]
        stack = _raw(ctx.stack)
        for left in reversed(range(SETTLE_TRIES)):
            db, root = _directory(stack, deployment)
            have = set(carry(db, address))
            keep = have and have - {c for c, _u in books_reached(stack.mnembook, back)}
            if keep == have:
                return None
            _write_carry(db, address, keep, ctx.signer)
            try:
                _pinned_anchor(db, root, signer=ctx.signer, now=now or _now_iso())
                return None
            except ConcurrentChange:
                if not left:
                    raise
    except Exception as exc:  # noqa: BLE001 — the seat stands; said so
        if isinstance(exc, AnchorRaised) and exc.landed:
            return None
        return (f"the channels given back could not be taken off this address's waiting cleanup command "
                f"({type(exc).__name__})")
    return None


def _directory(stack: Any, deployment: dict) -> tuple:
    from .invites import _directory_coords  # noqa: PLC0415
    d_book, d_ch = _directory_coords(deployment)
    return _open_settled(stack, d_book, d_ch)


def _still_reached_words(channels: Iterable[int]) -> str:
    n = len(list(channels))
    return (f"the chain shows this address still reaching {n} of the channels it was removed from, so no command names "
            f"their books; they are kept, and running the removal again sends it once the address no longer reaches them")


def issue_key_cleanup(ctx: Any, *, address: str, removed_channels: Iterable[int], deployment: dict,
                      now: Optional[str] = None) -> dict:
    """Send ONE cleanup command to `address`, now fully off, for the books it lost with `removed_channels` AND with
    every channel in its carry (removed by an earlier run that did not finish). INTERNAL: called only by the
    custodian's own tool paths (module docstring). Returns
    `{status: sent|undelivered|nothing_to_clean|failed, address, command_id?, seq?, books?, expires_at?, reason?,
    still_reached?}`: `still_reached` lists the removed channels the chain read as still reached through a removed seat (no
    command names them; they stay in the carry);
    it never raises past a removal that has landed."""
    from content import key_cleanup as kc  # noqa: PLC0415

    now = now or _now_iso()
    base = {"address": address}
    lost = {int(c) for c in removed_channels}

    def not_sent(why: str) -> dict:
        """Nothing was sent. The removal has landed, so a re-run finds nothing removed: the channels go into the carry,
        or the command would never name them."""
        note = note_removed(ctx, address=address, removed_channels=lost, deployment=deployment, now=now)
        if note["status"] == "noted":
            return {**base, "status": "failed",
                    "reason": f"{why}; nothing sent — the channels are kept: run the removal again to send it"}
        if note["status"] == "nothing_noted":            # this run removed nothing: it can promise nothing more
            return {**base, "status": "failed",
                    "reason": f"{why}; nothing sent — run the removal again to send what is still kept; a channel an "
                              f"earlier run said to flag by hand is not among it"}
        return {**base, "status": "failed", "unsent_channels": sorted(lost),
                "reason": f"{why}; nothing sent, and the removed channels could not be recorded: a re-run will not "
                          f"name them, so flag these by hand"}

    def record(db: Any, cmds: list, delivered: bool) -> None:
        for cmd in cmds:
            db.file_leaf(f"{_ledger_folder(address)}/{cmd['seq']:06d}.json",
                         json.dumps({"command": cmd, "delivered": delivered}, sort_keys=True).encode(),
                         signer=ctx.signer)
    try:
        custodian = getattr(ctx.signer, "ss58_address", None)
        stack = _raw(ctx.stack)
        mb = stack.mnembook
        exclude = _excluded(mb, address, deployment)
        for left in reversed(range(SETTLE_TRIES)):       # a lost anchor reads the ledger again: its seq may be taken
            db, root = _directory(stack, deployment)
            carried = carry(db, address)
            # a kept channel may have been given back since: a book the address reaches again is never named. It is
            # `held` in the carry instead, when it was REMOVED (module docstring): a read that lags answers from before
            # the removal, and dropping the channel on its word would lose the command for good
            gone = lost | set(carried)
            every = books_reached(mb, gone, exclude=exclude)
            free, seated = _without_reached(mb, address, every)
            books = [u for _c, u in free]
            held = {c for c in gone if seated.get(c) in gone}
            still = {"still_reached": sorted(held)} if held else {}
            cmds: list = []
            if books:
                if not custodian:
                    return not_sent("the hand has no signing address")
                seq = max([n for n, _p in _ledger_paths(db, address)] + [0]) + 1
                for i in range(0, len(books), kc.MAX_BOOKS):     # one command per address; split only past MAX_BOOKS
                    body = kc.build_command(genesis=deployment["genesis"], deployment=deployment["deployment_name"],
                                            target=address, book_uuids=books[i:i + kc.MAX_BOOKS],
                                            seq=seq + len(cmds), issued_at=now, custodian=custodian)
                    cmds.append(kc.signed(body, _sign(ctx.signer, kc.command_message(body))))
                record(db, cmds, False)                  # recorded BEFORE delivery: its seq is never reused
                # and its channels kept until it is delivered: a re-run finds nothing removed, and sends from these
                _write_carry(db, address, gone, ctx.signer)
            elif held != set(carried):
                _write_carry(db, address, held, ctx.signer)
            else:
                break
            try:
                _pinned_anchor(db, root, signer=ctx.signer, now=now)
                break
            except ConcurrentChange:
                if not left:
                    raise
            except AnchorRaised as exc:
                if not exc.landed:
                    raise
                break                                    # recorded: a re-run would only spend another seq on it
        if not books and held:
            return {**base, "status": "nothing_to_clean", **still, "reason": _still_reached_words(held)}
        if not books:
            return {**base, "status": "nothing_to_clean",
                    "reason": "no book this address lost is one a command may name"}
        deliver = _cleanup_deliverer(ctx)
        if not all(deliver(cmd) for cmd in cmds):
            return {**base, **still, "status": "undelivered", "books": len(books), "seq": cmds[0]["seq"],
                    "reason": "the command could not be sealed into the address's principal book (no principal "
                              "book or no verified enc_key): the custodian may rotate the books' keys (Q18); a "
                              "re-run of the removal sends it again"}
    except ConcurrentChange:
        return not_sent("the directory changed before the command was recorded")
    except Exception as exc:  # noqa: BLE001
        return not_sent(f"no cleanup command was recorded or delivered ({type(exc).__name__})")
    out = {**base, "status": "sent", "command_id": cmds[-1]["command_id"], "seq": cmds[-1]["seq"],
           "books": len(books), "expires_at": cmds[-1]["expires_at"], **still}
    if len(cmds) > 1:
        out["command_ids"] = [c["command_id"] for c in cmds]
    try:
        for left in reversed(range(SETTLE_TRIES)):       # on the ledger as it stands after the delivery
            db, root = _directory(stack, deployment)
            record(db, cmds, True)
            # only what THIS command named leaves the carry: a channel held or noted since stays
            _write_carry(db, address, set(carry(db, address)) - (gone - held), ctx.signer)
            try:
                _pinned_anchor(db, root, signer=ctx.signer, now=now)
                break
            except ConcurrentChange:
                if not left:
                    raise
    except Exception as exc:  # noqa: BLE001 — delivered; its entry still says so
        if isinstance(exc, AnchorRaised) and exc.landed:
            out["ledger"] = "delivered, and marked delivered in the ledger (the anchor landed, then the call raised)"
        elif isinstance(exc, AnchorRaised):
            out["ledger"] = (f"delivered; whether the ledger marks it delivered is not known ({exc}): "
                             "key_cleanup_status shows which")
        else:
            out["ledger"] = (f"delivered, but not yet marked delivered in the ledger ({type(exc).__name__}): "
                             f"key_cleanup_status goes on showing it undelivered")
    return out


def send_carried(ctx: Any, addresses: Iterable[str], *, deployment: dict, now: Optional[str] = None) -> list:
    """A command for each of `addresses` that still waits for one (its carry is not empty): what an earlier run removed
    and could not send. INTERNAL (the same callers as `issue_key_cleanup`). Never raises."""
    out = []
    try:
        db, _root = _directory(_raw(ctx.stack), deployment)
        waiting = [a for a in addresses if db.has_path(_carry_path(a)) and carry(db, a)]
    except Exception as exc:  # noqa: BLE001 — said, never taken for "nothing waits"
        return [{"address": a, "status": "failed",
                 "reason": f"whether a cleanup command still waits could not be read ({type(exc).__name__}) — re-run"}
                for a in addresses]
    for a in waiting:
        out.append(issue_key_cleanup(ctx, address=a, removed_channels=(), deployment=deployment, now=now))
    return out


def _would_send_carried(ctx: Any, mb: Any, addresses: list, deployment: dict) -> list:
    """The preview of `send_carried`: a row for each of `addresses` whose waiting command a real run would send now
    (`waiting: true`: it removes no seat), or that could not be read. Writes nothing, never raises."""
    from .invites import _directory_coords  # noqa: PLC0415

    def unread(a: str, exc: Exception) -> dict:          # said, never taken for "nothing waits"
        return {"address": a, "status": "failed",
                "reason": f"whether a cleanup command still waits could not be read ({type(exc).__name__})"}
    if not addresses:
        return []
    try:
        db = _open_loaded(_raw(ctx.stack), *_directory_coords(deployment))
    except Exception as exc:  # noqa: BLE001
        return [unread(a, exc) for a in addresses]
    out = []
    for a in addresses:
        try:
            if _waiting(mb, db, a, deployment)[0]:
                out.append({"address": a, "status": "would_send", "waiting": True})
        except Exception as exc:  # noqa: BLE001
            out.append(unread(a, exc))
    return out


def removed_channels(result: dict) -> list:
    """The channels a revocation result says were removed; when the removals could not be read back, every channel it
    set out to remove (a command never names a book the address still reaches, so naming one too many is safe)."""
    if result.get("removed") is None and result.get("unread_channels"):
        return sorted({int(c) for c in result["unread_channels"]})
    return sorted({int(r["channel_id"]) for r in (result.get("removed") or []) if "channel_id" in r})


def _namespace_channel(ctx: Any, path: str, *, inventory_book_uuid: Any, inventory_channel: Any) -> tuple:
    """`(channel, None)` for the namespace registered at `path` (a retired one too: its seats may still need
    removing), or `(None, why)`."""
    from .invites import _namespace_registrations  # noqa: PLC0415
    from .reads import _ns_channel  # noqa: PLC0415

    rows, err = _namespace_registrations(ctx, inventory_book_uuid=inventory_book_uuid,
                                         inventory_channel=inventory_channel)
    if err:
        return None, err
    chans = {int(_ns_channel(r["channel_id"])) for r in rows if r.get("path") == path and r.get("channel_id")}
    if not chans:
        return None, f"namespace {path} is not registered under this custodian"
    if len(chans) > 1:
        return None, f"namespace {path} is registered on more than one channel; reconcile the ledger first"
    return chans.pop(), None


# ---- the tools -----------------------------------------------------------------------------------------------

@tool("remove_from_namespace")
def remove_from_namespace(ctx: Any, *, path: str, deployment: dict, handle: Optional[str] = None,
                          address: Optional[str] = None, dry_run: bool = False,
                          inventory_book_uuid: Optional[str] = None, inventory_channel: Any = None,
                          committed_at: Optional[str] = None) -> dict:
    """The custodian takes a person (every address of theirs: each machine's seat) or ONE address (one machine) off
    ONE namespace's channel, read back, then sends each removed address ONE cleanup command naming the namespace's
    books. Exactly one of `handle` or `address`. `dry_run` lists the removals and sends nothing; its `cleanup` also
    lists an address already off whose earlier command still waits (`waiting: true`), which a real run sends.

    Emits `{tool, status: done|failed|planned|routed, path, channel_id, removals, removed, still_on, cleanup, txs}`:
    `cleanup` holds one `issue_key_cleanup` result per removed address, `txs` one `{address, channel_id, seat, tx}`
    per removal the chain accepted. `expire_seat` (tools/seat_terms.py, the seat-expiry sweep) removes through this
    tool too, as a custodian act."""
    from .revocation import Refused, _hand_addresses, _remove, _seats  # noqa: PLC0415

    name = "remove_from_namespace"
    now = committed_at or _now_iso()
    base = {"tool": name, "path": path}
    if bool(handle) == bool(address):
        return {**base, "status": "routed", "reason": "name exactly one of handle or address"}
    try:
        stack = _raw(ctx.stack)
        mb = stack.mnembook
        cid, why = _namespace_channel(ctx, path, inventory_book_uuid=inventory_book_uuid,
                                      inventory_channel=inventory_channel)
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed", "reason": f"the namespace could not be read ({type(exc).__name__})"}
    if why:
        return {**base, "status": "routed", "reason": why}
    cid = int(cid)
    if deployment.get("custodian_principal_channel") and cid == int(deployment["custodian_principal_channel"]):
        return {**base, "status": "routed", "reason": "the custodian's own principal book is never touched here"}
    if address:
        targets = [address]
    else:
        try:
            from .revocation import _open_directory  # noqa: PLC0415
            _db, _root, people = _open_directory(ctx, deployment["directory_databook"], deployment)
            doc = people.identity(handle)
        except Exception as exc:  # noqa: BLE001
            return {**base, "status": "routed", "reason": f"the directory could not be read ({type(exc).__name__})"}
        if doc is None:
            return {**base, "status": "routed", "reason": f"no one with handle {handle} here"}
        targets = [a["address"] for a in doc.get("addresses") or []]
    hand = _hand_addresses(ctx)
    if set(targets) & hand:
        return {**base, "status": "routed", "reason": "an address this hand signs with is never removed here"}
    try:
        seats = [(a, s) for a in targets for s in _seats(mb, a, [cid])]
    except Exception as exc:  # noqa: BLE001
        return {**base, "status": "routed", "reason": f"the access lists could not be read ({type(exc).__name__})"}
    removals = [{"address": a, "channel_id": c, "seat": s} for a, (c, s) in seats]
    out = {**base, "channel_id": cid, "removals": removals}
    if dry_run:
        leaving = {r["address"] for r in removals}
        return {**out, "status": "planned",
                "cleanup": [{"address": a, "status": "would_send"} for a in sorted(leaving)]
                + _would_send_carried(ctx, mb, [a for a in targets if a not in leaving], deployment)}
    refused, txs = [], []
    for a in targets:
        mine = [cs for aa, cs in seats if aa == a]
        if mine:
            try:
                refused += [{**f, "address": a} for f in _remove(ctx, mb, a, mine, receipts=txs)]
            except Refused as exc:
                refused.append({"address": a, "why": str(exc)})
    try:
        after = {(a, c, s) for a in targets for c, s in _seats(mb, a, [cid])}
    except Exception as exc:  # noqa: BLE001
        return {**out, "status": "failed",
                "cleanup": [note_removed(ctx, address=a, removed_channels=[cid], deployment=deployment, now=now)
                            for a in sorted({r["address"] for r in removals})],
                "reason": f"the access lists could not be read back ({type(exc).__name__}); no cleanup sent — re-run"}
    removed = [r for r in removals if (r["address"], r["channel_id"], r["seat"]) not in after]
    still_on = [{"address": a, "channel_id": c, "seat": s} for a, c, s in sorted(after)]
    gone = sorted({r["address"] for r in removed} - {r["address"] for r in still_on})
    cleanup = [issue_key_cleanup(ctx, address=a, removed_channels=[cid], deployment=deployment, now=now)
               for a in gone]
    cleanup += [note_removed(ctx, address=a, removed_channels=[cid], deployment=deployment, now=now)
                for a in sorted({r["address"] for r in removed} - set(gone))]
    # an address already off this namespace: a command an earlier run could not send goes now
    cleanup += send_carried(ctx, [a for a in targets if a not in {r["address"] for r in removals}],
                            deployment=deployment, now=now)
    out.update({"removed": removed, "still_on": still_on, "cleanup": cleanup, "txs": txs})
    if still_on:
        return {**out, "status": "failed", "refused": refused,
                "reason": f"{len(still_on)} seat(s) are still on — re-run to finish"}
    return {**out, "status": "done"}


@tool("key_cleanup_status")
def key_cleanup_status(ctx: Any, *, address: str, deployment: dict, now: Optional[str] = None) -> dict:
    """Every cleanup command issued to `address`, each with its answer: `confirmed`, `answered` (cannot_verify,
    expired_not_verified, refused), `pending`, or `unanswered`. Anything not confirmed past its expiry carries
    `flag: "cleanup not confirmed"`; the custodian may rotate the book's key (Q18). Read only."""
    from content import key_cleanup as kc  # noqa: PLC0415

    from .invites import _directory_coords  # noqa: PLC0415
    now = now or _now_iso()
    try:
        db = _open_loaded(_raw(ctx.stack), *_directory_coords(deployment))     # a read: it pins nothing
        entries = ledger_entries(db, address)
        carried = carry(db, address)
    except Exception as exc:  # noqa: BLE001
        return {"tool": "key_cleanup_status", "status": "routed", "address": address,
                "reason": f"the directory could not be read ({type(exc).__name__})"}
    read = _answer_reader(ctx)
    verify = _verifier()
    rows = []
    for e in entries:
        cmd = e["command"]
        if e.get("delivered"):
            st = kc.cleanup_status(cmd, read(address, cmd["command_id"]), now=now, verify=verify)
        else:
            st = {"status": "undelivered", "flag": "cleanup not sent"}
        rows.append({"command_id": cmd["command_id"], "seq": cmd["seq"], "issued_at": cmd["issued_at"],
                     "expires_at": cmd["expires_at"], "books": len(cmd.get("book_uuids") or ()), **st})
    flagged = [r["command_id"] for r in rows if r.get("flag")]
    out = {"tool": "key_cleanup_status", "status": "done", "address": address, "commands": rows, "flagged": flagged}
    if carried:
        try:
            owed, held = _waiting(_raw(ctx.stack).mnembook, db, address, deployment)
        except Exception:  # noqa: BLE001 — who still reaches them is not known: all of them flagged
            owed, held = carried, []
        # `carried` is what a command is OWED for (a console raises it as unfinished); a channel the address still
        # reaches, or was given back, is owed none now and is listed apart
        if owed:
            out["carried"] = {"channels": len(owed), "flag": "removed, and no command delivered for these yet"}
        if held:
            out["still_reached"] = {"channels": len(held)}
    return out


__all__ = ["issue_key_cleanup", "note_removed", "forget_regranted", "carry", "ledger_entries", "books_reached", "ledger", "removed_channels", "remove_from_namespace",
           "key_cleanup_status"]
