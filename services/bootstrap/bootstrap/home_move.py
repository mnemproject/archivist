"""Move an EXISTING archive's keyring escrow to a successor home (post-quantum design PD7, build plan PQ4).

The steps, in the order `ops/home-key-successor.py` runs them. Everything up to `link_successor` changes nothing any
service reads, and each step can be run again: the chain is the only state, and the new home key is recovered from it
with the PQ words, so it is never staged on disk.

  1. `create_successor`   a new book at the ROOT, written by the custodian only: the new home key granted v2 to the
                          custodian's PQ seed, plus the signed record, in ONE anchor, then reopened from the PQ seed.
  2. `adopt_successor`    pin the new home key in this stack's keyring (in memory); `flush_escrow` then converges
                          every held book key into the successor, the retired home key among them.
  3. `prove_successor`    from the chain and the PQ seed alone, every held key reopens and equals the keyring's.
  4. the caller SAVES the keyring, which now carries the pin. Before the switch, because a save can fail.
  5. `link_successor`     refuses unless that saved keyring pins the successor. Puts the moved marker on the principal
                          channel and the record at `/_successor.yobj` in it. THIS IS THE SWITCH: from here a service
                          whose keyring lacks the pin refuses to escrow until it loads the new keyring.

What this does NOT do: a key escrowed under the old home key keeps that exposure for good. The old grant and leaves
are public history. Copying old keys into the successor is for recovery only.

The book goes at the root rather than under `/system` because a namespace's writers may govern the channels below it,
and nobody but the custodian may ever seat a writer on the home book.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional


class HomeMoveError(RuntimeError):
    """The move cannot go on. The message says what was, and was not, written."""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def principal_home(stack: Any, custodian: str) -> "tuple[int, str]":
    """`(channel, book_uuid)` of the custodian's principal book: the home the escrow moves FROM."""
    from content.book_id import book_uuid
    cid = stack.mnembook.principal_channel_of(custodian)
    if not cid:
        raise HomeMoveError(f"{custodian} has no principal book on this chain")
    return int(cid), book_uuid(stack.mnembook.genesis_hash(), int(cid))


def open_public(stack: Any, home: "tuple[int, str]") -> Any:
    """The book at its ANCHORED root, for its public leaves only (a throwaway key: it opens nothing sealed)."""
    from content.archiver import Archiver
    from content.databook import Databook
    book = Databook(Archiver(stack.make_store(home[1]), stack.mnembook), channel_id=home[0], book_uuid=home[1],
                    key=bytes(32), repository=stack.repository)
    root = stack.mnembook.channel_custodian_metadata(home[0])
    if root:
        book.load(root)
    return book


def grants_in(leaves: Any, home_bk: str, out: Optional[dict] = None) -> dict:
    """{recipient: "v1" | "v2"} over grant leaves of the home key. The wrapped bytes decide, not the recorded scheme,
    and one v1 copy is enough to be exposed."""
    from content.keywrap import MAGIC_V2
    out = {} if out is None else out
    for leaf in leaves:
        if not isinstance(leaf, dict) or leaf.get("book_uuid") != home_bk:
            continue
        for who, wrapped in (leaf.get("grants") or {}).items():
            if out.get(who) != "v1":
                out[who] = "v2" if str(wrapped).lower().startswith(MAGIC_V2.hex()) else "v1"
    return out


def home_grants(book: Any, home_bk: str) -> dict:
    """The home key's grants as the book holds them now."""
    from content.escrow import read_escrow
    return grants_in(read_escrow(book)[2], home_bk)


def grant_history(stack: Any, home: "tuple[int, str]", live_kuri: str) -> "tuple[dict, bool]":
    """(every grant the home key EVER had, was the whole history read). A v1 grant replaced by a v2 one is still in
    an older version of the leaf, which is public."""
    from content.commit import path_history
    from content.escrow import home_grant_path
    store = stack.make_store(home[1])
    try:
        h = path_history(store, stack.mnembook.channel_commit_head(home[0]), home_grant_path(home[1]))
        kuris = [v["kuri"] for v in h["versions"] if v.get("kuri")]
        leaves = [json.loads(bytes(store.get(k))) for k in kuris]
    except Exception:  # noqa: BLE001 (a commit or leaf this store cannot read: not the whole history)
        return {}, False
    return grants_in(leaves, home[1]), not h["exhausted"] and live_kuri in kuris


def _moment(text: Any) -> Any:
    """A time as a commit or record tells it, or None. One without a zone is UTC."""
    from datetime import datetime, timezone
    try:
        at = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _ever_filed(stack: Any, home: "tuple[int, str]", wanted: Any, since: Any = None) -> "list[tuple[str, Any]]":
    """Every version of every leaf of a book whose path `wanted` accepts, from the first commit to the live root:
    `[(path, bytes)]`, removed ones too. RAISES when the history does not reach from the one to the other,
    unless what is wrong with it lies behind a commit older than `since` (a `_moment`). A date never ends the reading: it is
    what the writer said it was, and one wrong clock would hide everything beneath."""
    from content.commit import walk_commit_chain
    from content.commit_root import stable_commit_head
    from content.cascade import normalize_path
    from content.store import ContentMissing
    m, store = stack.mnembook, stack.make_store(home[1])
    for _look in range(3):                              # a save that lands between the two reads is not a gap: look again
        newer, head = m.channel_custodian_metadata(home[0]), stable_commit_head(m, home[0], store)
        top = next(iter(walk_commit_chain(store, head)), (None, {}))[1]
        if top.get("root_kuri") == newer:
            break
    book, kuris, begun, past = open_public(stack, home), set(), False, False

    def tree(root: str) -> set:
        book.load(root)
        return {(p, k) for p, k in dict(book.leaf_map()).items() if wanted(normalize_path(p))}
    kuris |= tree(newer) if newer else set()
    try:
        for _kuri, commit in walk_commit_chain(store, head):
            if commit.get("root_kuri") != newer:
                raise HomeMoveError(f"the history of {home[1]} has a gap: a version of it was saved that no commit records")
            at, begun = _moment(commit.get("committed_at")), True
            past = past or bool(since and at and at < since)
            rows = commit.get("documents")
            if rows:
                kuris |= {(d["path"], d["kuri"]) for d in rows
                          if d.get("kuri") and wanted(normalize_path(d.get("path") or ""))}
            elif commit.get("from_root_kuri") != commit.get("root_kuri"):    # it says nothing of what changed: look
                kuris |= tree(commit["root_kuri"])
            newer = commit.get("from_root_kuri")
        if newer or not begun:
            raise HomeMoveError(f"the history of {home[1]} does not reach back to its beginning")
    except (HomeMoveError, ContentMissing):             # damage; a store that does not answer is never excused
        if not past:
            raise
    return [(normalize_path(p), bytes(store.get(k))) for p, k in sorted(kuris)]


def home_not_post_quantum(stack: Any) -> Optional[str]:
    """Why the key that every book key of this archive is escrowed under is NOT safe from a quantum computer, or None. It is
    only when the escrow itself takes that home, and no grant of its key ever filed there, under any name, removed or
    not, was sealed the classical way: old versions are public and stay. After a move, the old home must never have held
    the new key either. Anything that cannot be read is a reason. Reads only.

    It cannot see a copy handed over off the chain or filed in somebody else's book, nor a commit whose list of what it
    changed leaves something out, nor one that a revert of the book took out of its history, nor, in the old home, one that
    lies behind both an older date and a damaged version. The tools that hand out keys all refuse the home's."""
    from datetime import timedelta
    from content.escrow import ESCROW_FOLDER, EscrowError, escrow_leaf_path, home_grant_path, open_escrowed_key
    from content.home_successor import PREDECESSOR_PATH
    try:
        home, why = stack._escrow_home_status()
        if home is None:
            return f"the escrow home cannot be read ({why})"
        book, path = open_public(stack, home), home_grant_path(home[1])
        moved = stack._check_escrow_home(home, book)
        if not home_grants(book, home[1]) or not book.has_path(path):
            return "the escrow home holds no grant of its key"
        for p, raw in _ever_filed(stack, home, lambda p: p.startswith("/keyring/")
                                  and not p.startswith(ESCROW_FOLDER + "/")):
            try:
                leaf = json.loads(raw)
            except ValueError:
                leaf = None
            if p == path and not grants_in([leaf], home[1]):
                return f"a version of {p} is not a grant of the home key"
            if "v1" in grants_in([leaf], home[1]).values():
                return "the home key is, or once was, sealed the classical way: move it to a post-quantum home first"
        if moved:
            old, key = principal_home(stack, stack.escrow.custodian), stack.escrow_home_key(home[1])
            if not switched(stack, home, old):
                return "the move to the post-quantum home is not finished: run it again first"
            entry = escrow_leaf_path(home[1])
            # The new key is no older than its home's record, and what is older cannot hold it: damage there says nothing.
            made = _moment(json.loads(book.read_public(PREDECESSOR_PATH)).get("created_at"))
            for _p, raw in _ever_filed(stack, old, lambda p: p == entry, since=made and made - timedelta(days=1)):
                try:
                    got = open_escrowed_key(json.loads(raw), home_book_uuid=old[1], home_key=stack.key_for(old[1]),
                                            book_uuid=home[1])
                except (EscrowError, ValueError):
                    continue                        # junk a writer filed under that name: it opens nothing
                if got == key:
                    return "the new home key was filed under the old one, which was sealed the classical way: it is exposed"
    except (HomeMoveError, EscrowError) as exc:
        return str(exc)
    except Exception as exc:  # noqa: BLE001
        return f"the escrow home could not be read ({type(exc).__name__}: {exc})"
    return None


def escrow_moved(stack: Any, old: "tuple[int, str]") -> bool:
    """Has the escrow left the principal book: the chain marker, the one fact every reader goes by."""
    from content.home_successor import moved_marker_kuri
    return stack.mnembook.has_arikuri(moved_marker_kuri(stack.mnembook.genesis_hash(), old[1]), old[0])


def marker_refusal(stack: Any, old: "tuple[int, str]") -> str:
    """Why the principal channel cannot carry the marker, or "". The chain takes a standalone arikuri on an `AdHoc`
    channel only, and never takes one again that was deleted there."""
    from content.home_successor import moved_marker_kuri
    m = stack.mnembook
    if escrow_moved(stack, old):
        return ""
    if m.channel_commit_policy(old[0]).get("granularity") != "AdHoc":
        return (f"the principal channel (ch{old[0]}) takes no standalone arikuris, so it cannot carry the marker that "
                f"says the escrow moved")
    if moved_marker_kuri(m.genesis_hash(), old[1]) in m.list_arikuris(old[0], include_deleted=True):
        return (f"the moved marker was once put on the principal channel (ch{old[0]}) and deleted, and the chain never "
                f"takes it again: only root can restore it (force_update_arikuri)")
    return ""


def filed_link(stack: Any, custodian: str, *, pq_public: Optional[bytes] = None, book: Any = None) -> "Optional[dict]":
    """The verified record at `/_successor.yobj` in the principal book, or None: absent, or not one the custodian
    signed (any writer of that book can put something there)."""
    from content.home_successor import SUCCESSOR_PATH, SuccessorError, verify_record
    old = principal_home(stack, custodian)
    book = book if book is not None else open_public(stack, old)
    if not book.root_kuri or not book.has_path(SUCCESSOR_PATH):
        return None
    try:
        return verify_record(json.loads(book.read_public(SUCCESSOR_PATH)), genesis=stack.mnembook.genesis_hash(),
                             custodian=custodian, predecessor=old, pq_public=pq_public)
    except (SuccessorError, ValueError):
        return None


def linked_successor(stack: Any, custodian: str, *, pq_public: Optional[bytes] = None,
                     book: Any = None) -> "Optional[dict]":
    """The signed record of the successor the escrow MOVED to, or None when it has not moved (no marker, whatever the
    principal book holds). Moved, but its link is gone or is not the custodian's: the successor's own copy is looked
    for among the custodian's books; of two, the one that recorded the switch, else the keyring's pin. Marked as moved
    with none to be found RAISES `NoSuccessor`."""
    from content.home_successor import NoSuccessor, SuccessorError
    if not escrow_moved(stack, principal_home(stack, custodian)):
        return None
    link = filed_link(stack, custodian, pq_public=pq_public, book=book)
    if link is not None:
        return link
    found = prepared_successors(stack, custodian, pq_public=pq_public)
    if not found:
        raise NoSuccessor("the principal channel is marked as moved, and no successor signed by the custodian exists. "
                          "If the archive was never moved, a writer of that channel put the marker there: do not "
                          "delete it (the chain never takes it again), move the escrow, which makes it true")
    if len(found) > 1:
        old, pin = principal_home(stack, custodian), stack.pinned_escrow_home()
        done = [r for r in found if switched(stack, (int(r["successor_channel"]), r["successor_book_uuid"]), old)]
        found = done if len(done) == 1 else [r for r in found if r["successor_book_uuid"] == pin]
        if not found:
            raise SuccessorError("the escrow moved, its link is missing, and more than one signed successor exists: "
                                 "load the keyring that pins the right one")
    return found[0]


def prepared_successors(stack: Any, custodian: str, *, pq_public: Optional[bytes] = None) -> "list[dict]":
    """Verified records of every successor already created for this custodian's home, linked or not (a move that
    stopped half way). SLOW on a large archive: it loads every anchored book the custodian configures, and one that
    cannot be read raises, since it could be the successor. Used by the operator's tools, never on a mint."""
    from content.book_id import book_uuid
    from content.home_successor import PREDECESSOR_PATH, SuccessorError, verify_record
    m = stack.mnembook
    genesis, old = m.genesis_hash(), principal_home(stack, custodian)
    out = []
    for cid in range(1, int(m.total_channels() or 0) + 1):
        if cid == old[0] or m.channel_configurator(cid) != custodian or not m.channel_custodian_metadata(cid):
            continue
        home = (cid, book_uuid(genesis, cid))
        book = open_public(stack, home)
        if not book.has_path(PREDECESSOR_PATH):
            continue
        try:
            out.append(verify_record(json.loads(book.read_public(PREDECESSOR_PATH)), genesis=genesis,
                                     custodian=custodian, predecessor=old, successor=home, pq_public=pq_public))
        except (SuccessorError, ValueError):
            continue                      # some other book's link, or not one the custodian signed: not ours to use
    return out


def _identities(stack: Any, signer: Any, pq_seed: Any) -> "tuple[Any, Any, bytes]":
    """`(EscrowConfig, PqIdentity, ML-DSA-87 private seed)`. `from_pq_seed` refuses the account's own seed."""
    from content import pqkeys
    from content.escrow import EscrowConfig
    from mnem_core.pq_seed import derive_pq_identity, pq_mini_secret
    cfg = EscrowConfig.from_pq_seed(signer, pq_seed)
    return cfg, derive_pq_identity(pq_seed), pqkeys.derive_signing_seed(pq_mini_secret(pq_seed))


def open_successor(stack: Any, home: "tuple[int, str]", *, signer: Any, pq_seed: Any) -> bytes:
    """The new home key, recovered from the CHAIN with the PQ seed, after the full check of the book."""
    from content import pqkeys
    from content.escrow import home_grant_path, open_home_key
    from content.home_successor import check_successor_home
    cfg, ident, sig_private = _identities(stack, signer, pq_seed)
    book = open_public(stack, home)
    check_successor_home(book, genesis=stack.mnembook.genesis_hash(), custodian=cfg.custodian,
                         predecessor=principal_home(stack, cfg.custodian), successor=home,
                         actants=stack.mnembook.channel_actants(home[0]), recovery_public=cfg.recovery_public,
                         pq_public=pqkeys.public_from_private(sig_private))
    return open_home_key(json.loads(book.read_public(home_grant_path(home[1]))), ident.private_bundle,
                         cfg.recovery_public)


def create_successor(stack: Any, *, signer: Any, pq_seed: Any, channel: Optional[int] = None,
                     committed_at: str = "") -> "tuple[int, str]":
    """Step 1 (CHAIN WRITES: a channel, its uuid, the custodian's seat, one anchor). Refuses when a successor already
    exists. `channel` reuses an EMPTY channel an interrupted run left. The new key reaches the caller through
    `adopt_successor`, from the chain; this returns the book only."""
    from content.book_id import book_uuid
    from content.crypto import generate_key
    from content.escrow import home_grant_path
    from content.home_successor import (BOOK_SUCCESSOR_TYPE_DOC, BOOK_SUCCESSOR_YTYPE, PREDECESSOR_PATH, NoSuccessor,
                                        successor_record)
    from content.keygrants import KEYGRANTS_TYPE_DOC, KEYGRANTS_YTYPE
    from physical.system_namespaces import ROOT
    m = stack.mnembook
    cfg, _ident, sig_private = _identities(stack, signer, pq_seed)
    cust = cfg.custodian
    old = principal_home(stack, cust)
    try:
        moved = linked_successor(stack, cust)
    except NoSuccessor:
        moved = None                                  # a false marker: this move makes it true
    if stack.pinned_escrow_home() or moved or prepared_successors(stack, cust):
        raise HomeMoveError("this archive already has an escrow-home successor; nothing was written")
    if marker_refusal(stack, old):
        raise HomeMoveError(f"{marker_refusal(stack, old)}; nothing was written")
    genesis = m.genesis_hash()
    if channel is None:
        cid, bk = stack.create_book(cust, signer=signer, namespace=ROOT)
    else:
        cid, bk = int(channel), book_uuid(genesis, int(channel))
        if m.channel_configurator(cid) != cust or not m.is_never_anchored(cid) or cid == old[0] \
                or m.channel_for_book(bk) != cid or bk in stack.keyring.book_uuids():
            raise HomeMoveError(f"channel {cid} is not an empty, unused channel of the custodian; nothing was written")
    stack.add_actant(cid, cust, signer=signer)
    if set(m.channel_actants(cid)) != {cust}:
        raise HomeMoveError(f"channel {cid} has a writer other than the custodian; no key was made")
    home, at = (int(cid), bk), committed_at or _now()
    home_key = generate_key()
    book = stack.open_book(bk, int(cid), key=home_key)
    book.define_type(KEYGRANTS_TYPE_DOC, signer=signer)
    book.define_type(BOOK_SUCCESSOR_TYPE_DOC, signer=signer)
    book.file_record(cfg.home_grant_yobj(bk, home_key), home_grant_path(bk), signer=signer, ytype=KEYGRANTS_YTYPE,
                     public=True)
    book.file_record(successor_record(genesis=genesis, custodian=cust, predecessor=old, successor=home,
                                      home_grant_recipient=cfg.recovery_public, created_at=at, signer=signer,
                                      pq_private=sig_private),
                     PREDECESSOR_PATH, signer=signer, ytype=BOOK_SUCCESSOR_YTYPE, public=True)
    book.anchor(signer=signer, committed_at=at, from_root="", summary="keyring escrow: the successor home book")
    if open_successor(stack, home, signer=signer, pq_seed=pq_seed) != home_key:
        raise HomeMoveError(f"channel {cid}: the home key did not reopen from the PQ words; the archive is unchanged")
    return home


def switched(stack: Any, home: "tuple[int, str]", old: "tuple[int, str]") -> bool:
    """Did the escrow move to THIS successor in full: the marker, and the successor's own record of the switch."""
    from content.home_successor import SWITCH_PATH
    return escrow_moved(stack, old) and open_public(stack, home).has_path(SWITCH_PATH)


def refuse_exposed(stack: Any, old: "tuple[int, str]", home: "tuple[int, str]", home_key: bytes) -> None:
    """Refuse a successor whose home key the old home holds: the retired v1 grant then opens everything in it. An entry
    of that name with anything else in it is junk a writer filed, and is said to be that."""
    from content.escrow import EscrowError, escrow_paths, open_escrowed_key
    book = open_public(stack, old)
    path = escrow_paths(book.leaf_map()).get(home[1])
    if path is None:
        return
    try:
        got = open_escrowed_key(json.loads(book.read_public(path)), home_book_uuid=old[1],
                                home_key=stack.key_for(old[1]), book_uuid=home[1])
    except (EscrowError, ValueError):
        got = None
    if got == home_key:
        raise HomeMoveError(f"the NEW home key ({home[1]}) is escrowed under the old one: this successor is exposed "
                            f"and must not be used; nothing was written")
    raise HomeMoveError(f"the old home holds an entry named after the successor ({path}) that is not its key: a "
                        f"writer of the principal book filed junk there. Unfile it and run this again; nothing was written")


def merge_escrowed(stack: Any, old: "tuple[int, str]", home: "tuple[int, str]", home_key: bytes) -> list:
    """Bring in, IN MEMORY, every escrowed key this keyring lacks, and return their books. Which side is right:

      * BEFORE the switch, the old home and the keyring must agree. An old entry that does not open, or opens to another
        key, refuses: one of the two is dead, and copying the wrong one would look proven.
      * AFTER it, the SUCCESSOR is the authority. A keyring that holds another key than the successor refuses (it may be
        an old backup, and filing its key would bury the only copy of the right one); a key it lacks comes from the
        successor, and from the old home only for a book the successor does not name."""
    from content.escrow import open_keyring
    genesis = stack.mnembook.genesis_hash()
    if old[1] not in stack.keyring.book_uuids():
        raise HomeMoveError(f"the keyring does not hold the old home key by name ({old[1]}); nothing was written")

    refuse_exposed(stack, old, home, home_key)

    def read(where: "tuple[int, str]", key: bytes) -> "tuple[dict, set]":
        got = open_keyring(open_public(stack, where), home_book_uuid=where[1], genesis=genesis, home_key=key)
        bad = {b for b in got["failed"] if b not in got["secrets"]}
        return got["keys"], bad | {b for b, k in got["keys"].items() if b in held and stack.key_for(b) != k}

    held, done = set(stack.keyring.book_uuids()), switched(stack, home, old)
    keys, wrong = read(old, stack.key_for(old[1]))
    if wrong and not done:
        raise HomeMoveError(f"these old escrow entries do not open to the keyring's key: {', '.join(sorted(wrong))}. "
                            f"Settle them with ops/keyring-escrow.py, or unfile an entry that is no book's; nothing "
                            f"was written")
    if done:
        there, differs = read(home, home_key)
        wrong = (differs | (wrong - set(there))) - {home[1]}
        if wrong:
            raise HomeMoveError(f"the chain holds other keys than this keyring for {', '.join(sorted(wrong))}: the "
                                f"keyring may be an old copy, or hold a newer key that was never filed. Load the "
                                f"newest one. Keep a copy before rebuilding one from the chain (ops/recovery-drill.py "
                                f"--pq-words --write-keyring); nothing was written")
        keys = {**keys, **there}
    new = sorted(set(keys) - held - {home[1]})
    for b in new:
        stack.keyring.set(b, keys[b])
    return new


def adopt_successor(stack: Any, home: "tuple[int, str]", *, signer: Any, pq_seed: Any) -> list:
    """Step 2 (CHAIN WRITE: one anchor of the successor). Pins the new home key in `stack.keyring`, IN MEMORY, and
    files every book key into the successor: those the keyring holds and those only the chain does. Returns the
    book uuids filed; raises if any is left out, and then takes the pin back out."""
    from content.home_successor import pin_name
    have = stack.pinned_escrow_home()
    key = open_successor(stack, home, signer=signer, pq_seed=pq_seed)
    if have is not None and (have != home[1] or stack.escrow_home_key(home[1]) != key):
        raise HomeMoveError("the keyring pins another escrow home, or another key for this one; nothing was written")
    if home[1] in stack.keyring.book_uuids():         # not `has`: a founding ring's default answers for any book
        raise HomeMoveError(f"the keyring holds {home[1]} as an ordinary book key, where a service on older code "
                            f"would escrow it under the old home key; remove that entry first")
    merge_escrowed(stack, principal_home(stack, signer.ss58_address), home, key)
    stack.keyring.set(pin_name(home[1]), key)
    try:
        base, want = stack.plan_escrow(home, verify=True)
        filed = stack.apply_escrow(home, base, want, signer=signer)
        if stack.plan_escrow(home, verify=True)[1]:
            raise HomeMoveError("some book keys are still missing from the successor; the archive is not switched")
    except BaseException:
        if have is None:
            stack.keyring._keys.pop(pin_name(home[1]), None)      # or a later save would keep a half-made move's pin
        raise
    return filed


def prove_successor(stack: Any, home: "tuple[int, str]", *, signer: Any, pq_seed: Any) -> dict:
    """Step 3 (reads only). From the chain and the PQ seed alone: every book key this keyring holds for this chain
    reopens and is equal, the retired home key included, and so does every book the old home names. Raises otherwise.
    Returns counts, never keys."""
    from content.escrow import escrow_paths, open_keyring
    cfg, ident, _sig = _identities(stack, signer, pq_seed)
    refuse_exposed(stack, principal_home(stack, cfg.custodian), home,
                   open_successor(stack, home, signer=signer, pq_seed=pq_seed))
    opened = open_keyring(open_public(stack, home), home_book_uuid=home[1], genesis=stack.mnembook.genesis_hash(),
                          recovery_private=ident.private_bundle, recovery_public=cfg.recovery_public)
    held = stack._escrow_candidates(home[1])
    bad = sorted(b for b in held if opened["keys"].get(b) != stack.key_for(b))
    old = principal_home(stack, cfg.custodian)
    absent = sorted(({old[1]} | set(escrow_paths(open_public(stack, old).leaf_map()))) - set(opened["keys"]))
    if bad or opened["failed"] or absent:
        raise HomeMoveError(f"the PQ words do not reopen every book key ({bad or absent or sorted(opened['failed'])}); "
                            f"the archive is not switched")
    return {"books_reopened": len(held), "scheme": "v2"}


def link_successor(stack: Any, home: "tuple[int, str]", *, signer: Any, pq_seed: Any, saved_keyring: str,
                   committed_at: str = "") -> bool:
    """Step 5, THE SWITCH (CHAIN WRITES: an anchor of the successor, the marker, an anchor of the principal book pinned
    to its live root). Proves the successor again first, and refuses unless the keyring SAVED at `saved_keyring` pins
    it. Each part is written only if missing, so it can be run again. False when nothing was missing."""
    from content.home_successor import (BOOK_SUCCESSOR_TYPE_DOC, BOOK_SUCCESSOR_YTYPE, ESCROW_SWITCH_TYPE_DOC,
                                        ESCROW_SWITCH_YTYPE, PREDECESSOR_PATH, SUCCESSOR_PATH, SWITCH_PATH,
                                        moved_marker, pin_name)
    from content.escrow import escrow_paths
    from content.keyring import KeyRing
    prove_successor(stack, home, signer=signer, pq_seed=pq_seed)
    m, cust, at, wrote = stack.mnembook, signer.ss58_address, committed_at or _now(), False
    saved, name = KeyRing.load(saved_keyring), pin_name(home[1])
    if name not in saved.book_uuids() or saved.key_for(name) != stack.escrow_home_key(home[1]):
        raise HomeMoveError(f"{saved_keyring} does not pin the successor: save the keyring first; not switched")
    old = principal_home(stack, cust)
    there = linked_successor(stack, cust)
    if there is not None and there["successor_book_uuid"] != home[1]:
        raise HomeMoveError("the escrow already moved to another successor; nothing was written")

    here = open_public(stack, home)
    if not switched(stack, home, old):
        # what the old home held when the escrow left it: anything filed there later was sealed under the retired key.
        # Written again when an earlier run stopped before the marker: old keys filed in between were no fault.
        book = stack.open_book(home[1], home[0], key=stack.escrow_home_key(home[1]))
        base = m.channel_custodian_metadata(home[0]) or ""
        book.load(base)
        book.define_type(ESCROW_SWITCH_TYPE_DOC, signer=signer)
        book.file_record({"ytype": ESCROW_SWITCH_YTYPE, "ytype_label": "Escrow Switch", "name": "escrow-switch",
                          "label": "escrow switch", "description": f"the keyring escrow left {old[1]}",
                          "uuid": home[1], "graph": [], "switched_at": at,
                          "predecessor_root": m.channel_custodian_metadata(old[0]) or ""},
                         SWITCH_PATH, signer=signer, ytype=ESCROW_SWITCH_YTYPE, public=True)
        book.anchor(signer=signer, committed_at=at, from_root=base, summary="keyring escrow: switched to this book")
        wrote = True
    if there is None:
        kuri = stack.make_store(old[1]).put(moved_marker(m.genesis_hash(), old[1]))
        m.add_arikuri(kuri, old[0], signer=signer, idempotent=True)
        if not escrow_moved(stack, old):
            raise HomeMoveError("the moved marker is not on the principal channel (it was deleted by an earlier "
                                "rollback, or the write did not land); the archive is not switched")
        wrote = True
    if filed_link(stack, cust) is None:
        base = m.channel_custodian_metadata(old[0]) or ""
        book = stack.open_book(old[1], old[0])
        book.load(base)
        book.define_type(BOOK_SUCCESSOR_TYPE_DOC, signer=signer)
        book.file_record(json.loads(here.read_public(PREDECESSOR_PATH)), SUCCESSOR_PATH, signer=signer,
                         ytype=BOOK_SUCCESSOR_YTYPE, public=True)
        book.anchor(signer=signer, committed_at=at, from_root=base,
                    summary=f"keyring escrow: succeeded by {home[1]}")
        wrote = True
    landed = filed_link(stack, cust)
    if landed is None or landed["successor_book_uuid"] != home[1]:
        raise HomeMoveError("switched, but the successor link did not read back from the principal book: run it again")
    late = sorted(set(escrow_paths(open_public(stack, old).leaf_map())) - {home[1]}
                  - set(escrow_paths(open_public(stack, home).leaf_map())))
    if late:                       # a service that asked just before the marker landed: its key is only in the old home
        raise HomeMoveError(f"switched, but these books were escrowed in the old home meanwhile: {', '.join(late)}. "
                            f"Run the move again to file them in the successor")
    return wrote


def old_home_at_the_switch(stack: Any, home: "tuple[int, str]", old: "tuple[int, str]") -> "Optional[dict]":
    """`{path: kuri}` of the old home when the escrow left it, or None when the successor holds no switch record."""
    from content.home_successor import SWITCH_PATH
    here = open_public(stack, home)
    if not here.has_path(SWITCH_PATH):
        return None
    then = open_public(stack, old)
    then.load(json.loads(here.read_public(SWITCH_PATH))["predecessor_root"])
    return dict(then.leaf_map())


def escrowed_since_the_switch(stack: Any, home: "tuple[int, str]", old: "tuple[int, str]") -> "Optional[list]":
    """Books whose entry in the OLD home changed after the switch. Only code from before PQ4 does that, and each one
    is sealed under the retired home key for good. None when the switch record is missing: not known, never "none"."""
    from content.escrow import escrow_paths
    was = old_home_at_the_switch(stack, home, old)
    if was is None:
        return None
    now = dict(open_public(stack, old).leaf_map())
    return sorted(b for b, p in escrow_paths(now).items() if was.get(p) != now[p])


__all__ = ["HomeMoveError", "adopt_successor", "create_successor", "escrow_moved", "escrowed_since_the_switch",
           "filed_link", "link_successor", "linked_successor", "marker_refusal", "merge_escrowed",
           "old_home_at_the_switch", "open_public", "open_successor",
           "prepared_successors", "principal_home", "prove_successor", "refuse_exposed",
           "switched"]
