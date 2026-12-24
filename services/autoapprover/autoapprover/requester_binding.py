"""THE REQUESTER BINDING — before the loop acts FOR a request's `requester`, prove that address filed it.

WHY THIS EXISTS. Every kind this loop auto-executes is carried out FOR the leaf's `requester`: a balance
transfer to its target, a read/write grant to the requester, a book, a stream capability sealed to it. A
seated actant holds the request book's content key and an actant seat, so on the kilai lane
(`ops/file-request-kilai.py`) it can stage ANY leaf at ANY path — a `grant_read` or `grant_balance` naming
another address lands `pending`, and nothing upstream refuses it (proof:
`tests/test_kilai_request_requester_forgery.py`). The custodian console closed this for its human routes
(mnem-cloud `custodian_session/requester_binding.py`); this module is the same check for the loop, where no
human is in the way at all.

THE EVIDENCE. Every write lands a COMMIT yObj (`content.commit.build_commit`) signed with the anchoring key,
whose `documents[]` row pins each leaf it wrote as `(path, kuri, change)`. The index stamps each path row
with `created_commit` — the landed commit that FIRST added the path, which later re-files keep
(`index.repository.row_facts`).

THE INDEX IS NOT EVIDENCE. Its stamps are PUSHER-WRITTEN: any actant of the request book's channel can
re-project the book (`POST /books/{book}/projection` deletes and re-creates rows stamped with a commit the
pusher names; `POST /projection/stamp` fills null stamps from pusher-supplied data). So `created_commit`
only says WHERE to look; everything that binds is read out of the signed commit itself. Without that, an
actant re-points the stamp at the custodian's own `routed` re-file of a forged leaf — signed by a trusted
key, attesting the path at the leaf's kuri with the ask unchanged — and the binding would accept it. So for
the leaf being decided:

  1. the index row for its path names the leaf's CURRENT kuri, and the leaf there IS the request being
     decided (re-read and compared);
  2. the commit the row names, fetched by kuri (the store re-hashes it), verifies under its own `signer`
     (`content.commit.verify_commit_signature`), and was written to THIS request book (its signed `uuid`
     is `content.commit.commit_uuid(book, seq)`) — a commit from another book attests nothing here;
  3. its `documents[]` row for that path is `change == "added"`: the signed commit itself says it FILED the
     path. A re-file of an existing path is always `modified` (treebook, databook and the kilai diff), so a
     stamp re-pointed at a re-file is refused no matter who signed it;
  4. that ORIGINAL leaf carries the same ask (`ASK_FIELDS`) as the one being decided — so an ask edited
     after filing is refused;
  5. the signer is the request's `requester`, or a configured TRUSTED FILER (the custodian's own key, and
     any ingress drain that already enforced `requester == by`) — and a trusted filer's leaf, as filed, is
     `pending`. A trusted key only ever files an ask as pending; one that records `added` for a leaf that
     is already routed/in_progress is a re-file that landed after another actant removed the path, not a
     filing.

WHY THE FILING, NEVER THE LATEST WRITE. The custodian re-files a leaf under its own (trusted) key when it
advances or routes it. Checking the commit that LAST wrote the leaf would let that re-file launder a forged
ask: stage `pending` naming V, wait for a re-file, and the loop then sees a trusted signer. 3 and 5 hold
that line in the signed bytes, so it no longer rests on which commit the index stamp names.

Every gap — no row, no stamp, an unsigned or unverifiable commit, a commit from another book, a commit that
does not FILE the path, an unreadable leaf — FAILS CLOSED with a reason. The loop then ROUTES the request to a human instead of
executing it; the remedy for an honest requester is to re-file in their own name.

RESIDUAL (stated, not solved): a requester's OWN earlier, genuine ask can be re-staged by another actant at
its original kuri. That re-opens an ask the requester really made; it cannot attribute a new one.

RESIDUAL (trusted filers): any trusted-key commit carrying an `added` row for the path, a pending leaf and
the same ask binds, whether or not it was a genuine filing. E.g. a trusted fork/seed/migration of a request
book (bootstrap `Stack.provision_book` marks seeded leaves `added`) would turn still-pending forged leaves
into custodian filings. Keep the trusted-filer set narrow: the custodian key + drain keys only.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from typing import Any, Optional


class RequesterUnbound(Exception):
    """The request's `requester` is not proven to be the address that filed it. `str()` is the reason."""
    #: True: the index has not recorded the filing yet, so asking again in a moment can give another answer
    not_yet = False


class NotRecordedYet(RequesterUnbound):
    """Nothing is known about who filed it, because the index is still behind. A refusal like any other, and the one
    that passes by itself: the requester has nothing to file again."""
    not_yet = True


#: The fields that ARE the ask (`physical.requests.build_request`). Everything else on a request leaf is the
#: authority's bookkeeping (`status`, `routed_to`, `response`, `result`, labels) and changes on a re-file.
ASK_FIELDS = ("uuid", "kind", "target", "requester", "created_at", "amount", "params", "in_reply_to")


def _ask(y: dict) -> dict:
    return {k: y.get(k) for k in ASK_FIELDS}


def _commit_verifies(commit: dict, verify: Callable[[str, bytes, str], bool]) -> bool:
    from content.commit import verify_commit_signature
    try:
        return verify_commit_signature(commit, verify) is True     # None (unsigned) is not a yes
    except Exception:  # noqa: BLE001 — a malformed signature/address is "does not verify"
        return False


def _commit_is_for_book(commit: dict, book: str) -> bool:
    from content.commit import commit_uuid
    try:
        return bool(book) and commit.get("uuid") == commit_uuid(book, int(commit["seq"]))
    except Exception:  # noqa: BLE001 — no/odd seq ⇒ cannot show the book ⇒ not this book
        return False


def check_requester_binding(req: dict, *, path: str, kuri: str, book: str,
                            index_row: Callable[[str], Optional[dict]],
                            fetch_object: Callable[[str], bytes],
                            read_leaf: Callable[[str, str], dict],
                            verify: Callable[[str, bytes, str], bool],
                            trusted_filers: Iterable[str] = ()) -> str:
    """Return the address that FILED the request at `(path, kuri)`, or raise `RequesterUnbound`.

    `book` is the request book's uuid — the `book` its commits are built under (`build_commit(book=...)`).
    Seams: `index_row(path)` → the index's row facts (`kuri`, `created_commit`); `fetch_object(kuri)` → the
    raw bytes at that kuri, hash-verified; `read_leaf(path, kuri)` → the unsealed request yObj at that kuri;
    `verify(address, message, sig_hex)` → sr25519."""
    requester = str(req.get("requester") or "")
    if not requester:
        raise RequesterUnbound("this request names no requester")
    try:
        row = index_row(path)
    except Exception as exc:  # noqa: BLE001 — cannot look ⇒ cannot prove ⇒ refuse
        raise RequesterUnbound(f"could not read the index row for {path}: {exc}") from None
    if not row:
        raise NotRecordedYet(f"it is not recorded yet, try again in a moment (the index holds no row for {path})")
    if row.get("kuri") != kuri:
        raise RequesterUnbound(f"the leaf at {path} moved while it was being decided (book {kuri}, "
                               f"index {row.get('kuri')})")
    try:
        current = read_leaf(path, kuri)
    except Exception as exc:  # noqa: BLE001
        raise RequesterUnbound(f"could not re-read the leaf at {path}: {exc}") from None
    if current != req:
        raise RequesterUnbound(f"the request being decided is not the leaf at {path}")
    filed_kuri = row.get("created_commit")
    if not filed_kuri:
        raise NotRecordedYet(f"it is not recorded yet, try again in a moment (the index has no filing stamp for {path}, "
                             f"so who filed it cannot be shown)")
    try:
        commit = json.loads(fetch_object(filed_kuri))
    except Exception as exc:  # noqa: BLE001
        raise RequesterUnbound(f"could not read the commit {filed_kuri} that filed {path}: {exc}") from None
    if not isinstance(commit, dict) or not _commit_verifies(commit, verify):
        raise RequesterUnbound(f"the commit that filed {path} is not signed by a verifiable key")
    if not _commit_is_for_book(commit, book):
        raise RequesterUnbound(f"the signed commit {filed_kuri} was not written to this request book, so it "
                               f"cannot show who filed {path}")
    # ONLY an `added` row FILES the path; `change` sits inside the signed commit. A re-file (the custodian's
    # `routed` advance, a relay, another actant's re-stage) is `modified` — the index stamp may name one,
    # since any actant of the channel can rewrite it, but it attests nothing about who filed the ask.
    rows = [d for d in commit.get("documents") or () if isinstance(d, dict) and d.get("path") == path
            and d.get("kuri") and d.get("change") == "added"]
    if not rows:
        raise RequesterUnbound(f"the signed commit {filed_kuri} does not attest FILING a leaf at {path} (no "
                               f"`added` row for it) — the index's filing stamp does not name the filing")
    signer = str(commit["signer"])
    trusted = {str(t) for t in trusted_filers if t}
    if signer != requester and signer not in trusted:
        raise RequesterUnbound(f"this request names {requester} as its requester, but it was filed by "
                               f"{signer} — a request may only be filed in one's own name")
    filed_leaf = rows[-1]["kuri"]
    if filed_leaf == kuri:
        original = current
    else:
        try:
            original = read_leaf(path, filed_leaf)
        except Exception as exc:  # noqa: BLE001
            raise RequesterUnbound(f"could not read the leaf as it was filed at {path}: {exc}") from None
    if not isinstance(original, dict) or _ask(original) != _ask(req):
        raise RequesterUnbound(f"the ask at {path} is not the one {signer} filed — it was changed after filing")
    if signer in trusted and original.get("status") != "pending":
        # A trusted key FILES asks as pending; an `added` leaf it wrote with any other status is a re-file
        # that landed after the path was removed (by any actant), not a filing on the requester's behalf.
        raise RequesterUnbound(f"the leaf {signer} wrote at {path} was {original.get('status')!r}, not "
                               f"'pending' — that is a re-file, not the filing, so who filed it cannot be shown")
    return signer


class BookRequesterBinding:
    """`check_requester_binding` over the loop's own request book (a `physical.inventory.PrincipalBook`).

    Callable as `binding(request) -> filer`, the shape `Executor(bind_requester=...)` takes. The leaf's
    current kuri and both leaf reads come from the book (its tree + store, unsealed with the book key); the
    commit is fetched from the same content-addressed store; `index_row(path)` is the index's row facts for
    the request book (live: `stack.repository.leaf_row(book_uuid, path)`)."""

    def __init__(self, request_book: Any, *, index_row: Callable[[str], Optional[dict]],
                 verify: Callable[[str, bytes, str], bool], trusted_filers: Iterable[str] = ()) -> None:
        self._book = request_book
        self._index_row = index_row
        self._verify = verify
        self._trusted = frozenset(str(t) for t in trusted_filers if t)

    def _read_leaf(self, _path: str, kuri: str) -> dict:
        return json.loads(self._book._tree.retrieve_leaf(kuri, key=self._book.key))

    def _fetch_object(self, kuri: str) -> bytes:
        return bytes(self._book.archiver.store.get(kuri))

    def __call__(self, req: dict) -> str:
        from physical.requests import shard_path
        try:
            path = shard_path(str(req["created_at"]), str(req["uuid"]))
        except Exception:  # noqa: BLE001
            raise RequesterUnbound("this request has no created_at/uuid to locate its leaf by") from None
        kuri = self._book._tree.leaf_map().get(path)
        if not kuri:
            raise RequesterUnbound(f"the request book holds no leaf at {path}")
        return check_requester_binding(req, path=path, kuri=kuri, book=str(self._book.book_uuid),
                                       index_row=self._index_row,
                                       fetch_object=self._fetch_object, read_leaf=self._read_leaf,
                                       verify=self._verify, trusted_filers=self._trusted)


# ---- WHO WROTE A STATUS — before the loop acts on a request's recorded DECISION -------------------------------
#
# The binding above proves who FILED an ask. Some lanes also act on a DECISION already recorded on the leaf: the
# restore lane answers a record whose `status` is `done` / `in_progress` (approved) or `rejected` (declined). A
# status is just a field on a leaf any seated actant can re-stage (see the module note), so acting on it by its
# path alone lets anyone approve their own restore past the human gate, or override a reject rule. The proof:
#
#   1. the record being acted on IS the leaf at its path, at the leaf's CURRENT kuri (re-read and compared);
#   2. walking the book's commit chain back from its stable head, the NEWEST commit that recorded that path
#      recorded it AT THAT KURI (`added`/`modified`) — a re-stage that left no row, or any later write, fails;
#   3. that commit verifies under its own `signer` and was written to THIS book (`commit_uuid(book, seq)`).
#
# The caller then requires the signer to be one of ITS trusted decision-writers (the custodian's key, the loop's
# own key) — never the requester, never an ingress drain (those file asks, they do not decide them).
#
# RESIDUAL (stated, not solved): every commit's `previous_commit_kuri` is chosen by its writer, so an actant can
# re-stage an EARLIER custodian-written version of the same leaf (byte-identical blob) and link its own commit
# past the custodian's later write. That re-opens a decision the custodian really recorded for this request —
# it cannot make a new one, and a lane that acts on it re-runs its own checks (the restore fulfilment re-reads
# the chain and the custodian's records every time).

#: Commits walked looking for the path's latest write before giving up (fail closed: the status is unproven).
STATUS_HISTORY_COMMITS = 2000


class StatusUnproven(Exception):
    """Who wrote a request leaf's current status cannot be shown. `str()` is the reason."""


def check_status_writer(record: dict, *, path: str, kuri: str, book: str, head: Optional[str], store: Any,
                        read_leaf: Callable[[str, str], dict], verify: Callable[[str, bytes, str], bool],
                        max_commits: int = STATUS_HISTORY_COMMITS) -> str:
    """Return the address whose signed commit last wrote `record` at `(path, kuri)`, or raise `StatusUnproven`.

    `head` is the book's stable commit head; `store.get(kuri)` returns raw bytes (hash-verified); `read_leaf`
    unseals the leaf at a kuri. Every gap fails closed with a reason."""
    from content.commit import path_history

    try:
        current = read_leaf(path, kuri)
    except Exception as exc:  # noqa: BLE001
        raise StatusUnproven(f"could not re-read the leaf at {path}: {type(exc).__name__}") from None
    if current != record:
        raise StatusUnproven(f"the record being acted on is not the leaf at {path}")
    if not head:
        raise StatusUnproven("the book has no commit head, so who wrote the status cannot be shown")
    try:
        hist = path_history(store, head, path, limit=1, max_commits=max_commits)
    except Exception as exc:  # noqa: BLE001 — an unreadable or cyclic chain proves nothing
        raise StatusUnproven(f"could not walk the commit chain for {path}: {type(exc).__name__}") from None
    if not hist["versions"]:
        raise StatusUnproven(f"no recorded commit in the last {hist['commits_walked']} wrote {path}")
    last = hist["versions"][0]
    if last.get("kuri") != kuri or last.get("change") not in ("added", "modified"):
        raise StatusUnproven(f"the leaf at {path} is not the one its latest recorded commit wrote — it was "
                             f"changed outside a recorded commit")
    try:
        commit = json.loads(bytes(store.get(last["commit_kuri"])))
    except Exception as exc:  # noqa: BLE001
        raise StatusUnproven(f"could not read the commit that wrote {path}: {type(exc).__name__}") from None
    if not isinstance(commit, dict) or not _commit_verifies(commit, verify):
        raise StatusUnproven(f"the commit that wrote {path} is not signed by a verifiable key")
    if not _commit_is_for_book(commit, book):
        raise StatusUnproven(f"the commit that wrote {path} was not written to this book")
    return str(commit["signer"])


class BookStatusWriter:
    """`check_status_writer` over the loop's own request book (a `physical.inventory.PrincipalBook`): callable
    as `writer(record) -> signer`. The head is the chain's stable commit head for the book's channel."""

    def __init__(self, request_book: Any, *, verify: Callable[[str, bytes, str], bool],
                 max_commits: int = STATUS_HISTORY_COMMITS) -> None:
        self._book = request_book
        self._verify = verify
        self._max = max_commits

    def __call__(self, record: dict) -> str:
        from content.commit_root import stable_commit_head
        from physical.requests import shard_path
        try:
            path = shard_path(str(record["created_at"]), str(record["uuid"]))
        except Exception:  # noqa: BLE001
            raise StatusUnproven("this record has no created_at/uuid to locate its leaf by") from None
        kuri = self._book._tree.leaf_map().get(path)
        if not kuri:
            raise StatusUnproven(f"the request book holds no leaf at {path}")
        store = self._book.archiver.store
        try:
            head = stable_commit_head(self._book.archiver.mnembook, self._book.channel_id, store)
        except Exception as exc:  # noqa: BLE001
            raise StatusUnproven(f"could not read the book's commit head: {type(exc).__name__}") from None
        return check_status_writer(
            record, path=path, kuri=kuri, book=str(self._book.book_uuid), head=head, store=store,
            read_leaf=lambda _p, k: json.loads(self._book._tree.retrieve_leaf(k, key=self._book.key)),
            verify=self._verify, max_commits=self._max)
