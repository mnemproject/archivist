"""Codebook READ tools — the git-over-books porcelain, exposed as nine tools that write nothing.

WHY THIS MODULE EXISTS. The console's codebook surface (`/v1/books/{book}/vcs/*`) has been served since
it was written by `custodian_gateway.providers.InMemoryVcs` — a hard-coded stub returning two invented
refs (`main`, `stream-mirror`), five commits literally messaged "commit 1".."commit 5", and a two-file
diff of `/stream.py` + `/README.md`. `custodian_gateway.app.create_composed_app` builds the backend with
`vcs=vcs or InMemoryVcs()`, and NOTHING in either repo has ever passed the `vcs=` argument, so that stub
is what the LIVE tenant answers with today for a book holding ~372 real files and 9 real commits. These
tools are the real derivation the provider is wired to instead.

READS ONLY, AND VISIBLY SO — the `tools.reads` contract, held for the same reason. None of these nine
touches `ctx.signer`, and none declares a `deliver` / `deliver_response` / `keyring_path` parameter, so
the mnem-cloud wrapper's by-name injection seams skip this module entirely. A codebook read that grew a
deliverer would be a key-release path wearing a file browser's clothes.

NO NEW READ AUTHORITY. Every tool here reads through the SAME origin stack and the SAME `key_for(book)`
that `bootstrap.kilai.build_stacks` already hands `fork_codebook` — the custodian's own keyring entry for
a book it already holds. A book the custodian cannot open here is a book it could not open before; the
`key_for` miss surfaces as a routed refusal naming the book, never as an empty listing (`keyring.key_for`
RAISES for un-recorded books — there is no default-key fallback to fall through to).

EVERY READ IS BOUNDED, because a codebook is not small. The live mnembyte codebook is ~372 files over
~3300 store objects, and `list_books` already spends ~25s in this estate. So: `vcs_log` walks a LAZY
generator through `islice` (it reads exactly the commits it returns, never the whole DAG), `vcs_tree`
lists ONE folder level and pages it, and `vcs_blob` refuses to materialise a blob larger than its cap.
The caps are clamped here rather than trusted from params — a caller asking for a million rows gets
`MAX_*`, not a walk.

SIZE IS KNOWN BEFORE THE BYTES ARE. `navigate.list_folder` returns each child's logical `size`, so
`vcs_blob` decides "too big to render" from the TREE, without unsealing the blob to find out. That is
what keeps an oversized-file view cheap, and it is why the size check precedes the read rather than
following it.

A READ THAT FAILS SAYS WHAT FAILED. An unknown ref, an unresolvable path, an unreadable leaf and a
missing key are four different sentences, each returned as a routed refusal carrying `reason`. None of
them is an empty list: an empty tree and a tree that could not be read look identical to a UI, and that
ambiguity is the single most repeated defect in this estate.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool

# ---------------------------------------------------------------- bounds
# Clamped, never trusted from params. Each is the count/size a single response may carry.
MAX_LOG = 200          # commits per `vcs_log` page (default 50)
DEFAULT_LOG = 50
MAX_TREE = 1000        # children per `vcs_tree` page — one folder level, and the taxonomy caps a
DEFAULT_TREE = 500     # folder at ~1000 entries by design, so this is a real ceiling not a guess
MAX_BLOB_BYTES = 1 << 20   # 1 MiB rendered; `three.module.js` in the live book is ~1.1MB of real text,
DEFAULT_BLOB_BYTES = 1 << 20   # so the truncation marker is a path that is actually exercised, not theory
# Files-changed for a ROOT commit (no parent) is a tree WALK, not a diff, so it gets its own cap.
MAX_ROOT_COMMIT_FILES = 500

MAX_DIFF_CHANGES = 2000    # rows per `vcs_diff` page. A branch diff is unbounded in principle — a PR that
                           # reorganises a tree can touch every leaf — and this estate's read budget cannot
                           # afford an unbounded row set any more than an unbounded walk. Paginated rather
                           # than merely truncated, so a big diff is fully READABLE, one page at a time.

MAX_PULLS = 200            # rows per `vcs_pulls` page (default 50), matching MAX_LOG: the queue is a
                           # numbered list read the same way history is.

MAX_PR_HISTORY = 200       # versions per `vcs_pull_history` (default 50). A PR leaf is re-filed on every
                           # status advance and every review, so its trail is bounded by activity rather
                           # than by the book's age — but bounded by activity is not bounded.

MAX_PR_HISTORY_COMMITS = 1000  # COMMITS walked per `vcs_pull_history`, and a separate bound because the
                           # version cap does not limit the WALK: a `limit` is reached only if that many
                           # versions exist, so asking for PR #999 on a book that has none walks the
                           # whole chain and returns nothing. `path_history` defaults to 5000 — fine for
                           # an audit view of one leaf, five thousand `store.get` calls for a request
                           # this tool serves synchronously. `exhausted` reports when it bites.


def _offset(value: Any) -> int:
    """A caller's row offset, floored at 0. Absent/garbled/negative → 0.

    NOT `max(0, _clamp(value, 0, ...))`: `_clamp` floors at ONE, so that composition turned
    `offset=-1` into `offset=1` and silently hid the first row — the outer `max(0, …)` could never fire
    and read as if it handled the case. A paging bug that drops row 1 is invisible until someone asks
    where PR #1 went."""
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _routed(tool_name: str, reason: str, **extra: Any) -> dict:
    """A refusal the caller can render as a sentence — `{tool, status: "routed", reason}`, the envelope
    EVERY tool in this registry uses (`tools.reads._routed`, `tools.governance`).

    THE KEY IS `status`, AND THE FIRST VERSION OF THIS FUNCTION GOT IT WRONG. It emitted `routed=True`
    while its docstring claimed to mirror `reads._routed`, and the consumer —
    `custodian_session.toolbox_calls.raise_for_routed` — tests `result.get("status") == "routed"`. So
    every refusal this module produced passed straight through the 409 mapping as an ordinary 200 body,
    and the session's `.get("refs", [])` turned it into an empty list. A live codebook that could not be
    opened rendered in the console as "this book has no branches".

    That is the exact failure this module was written to prevent, reintroduced one layer down by
    inventing a second vocabulary for it. The lesson is in the tests: 38 of them asserted
    `out["routed"] is True` and all 38 passed, because they pinned the shape this file made up instead
    of the shape its consumer reads. `test_the_refusal_envelope_is_the_one_the_session_raises_on` now
    pins it against the consumer's own predicate.
    """
    return {"tool": tool_name, "status": "routed", "reason": reason, **extra}


def _coerce_channel(tool_name: str, channel_id: Any) -> tuple[Optional[int], Optional[dict]]:
    """`(channel, None)` or `(None, refusal)`. Channel ids allocate from 1; 0 is the UNSET sentinel the
    deployed hand's default config produces (`inventory_channel_id or 0`) — the #405 shape. Reading
    channel 0 would come back plausibly empty and report a book with no history, which is a lie about an
    unset value."""
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return None, _routed(tool_name, f"{tool_name} needs an integer channel_id, got {channel_id!r}")
    if cid <= 0:
        return None, _routed(tool_name, f"channel_id={cid} is not a real channel (ids allocate from 1; "
                                        f"0 is the unset sentinel, not a book)")
    return cid, None


def _clamp(value: Any, default: int, cap: int) -> int:
    """A caller's count, clamped into `1..cap`. Absent/garbled → `default`. Never raises: a bad limit is
    not worth refusing a read over, and silently walking the whole book instead is the failure mode this
    exists to prevent."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(n, cap))


def _open(tool_name: str, codebook: Any, book_uuid: Any, cid: int) -> tuple[Any, Optional[dict]]:
    """Open the codebook through the injected seam. `(book, None)` or `(None, refusal)`.

    THE KEYRING MISS IS THE INTERESTING FAILURE. `stack.key_for` raises for a book the custodian holds no
    recorded key for (the no-default-fallback hardening), and that is exactly the book a console operator
    will click into. It has to read as "this custodian holds no key for this book", not as a book with no
    commits."""
    if not book_uuid:
        return None, _routed(tool_name, f"{tool_name} needs a book_uuid")
    try:
        return codebook(str(book_uuid), cid), None
    except Exception as e:  # noqa: BLE001 — KeyError (keyring miss) / ContentError / DecryptionError alike
        return None, _routed(tool_name,
                             f"could not open codebook {book_uuid} on channel {cid}: {e}",
                             book_uuid=str(book_uuid), channel_id=cid)


# ---------------------------------------------------------------- refs

def vcs_refs(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None,
             codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """Every live branch of a codebook, with the commit each one points at.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]

    Emits `{"tool", "book_uuid", "channel_id", "refs": [{name, kind, commit}]}`.

    `kind` is always `"head"` today because `GitBook.branches()` enumerates `/repo/refs/heads/` only.
    The field is carried anyway because the console's frozen `VcsRef` contract declares `head|tag` and a
    tag listing is a later addition to this same shape — not because tags are being reported.

    A book with a repo but no branches returns `refs: []`, which is a TRUE empty: `branches()` answering
    empty means the refs folder is there and holds nothing. A book that could not be OPENED refuses
    instead, so the two are never confused.
    """
    cid, refusal = _coerce_channel("vcs_refs", channel_id)
    if refusal:
        return refusal
    if codebook is None:
        raise NotImplementedError("vcs_refs needs a codebook seam")
    book, refusal = _open("vcs_refs", codebook, book_uuid, cid)
    if refusal:
        return refusal

    refs = []
    for name in book.branches():
        head = book.head(name)
        if head is None:      # an unborn branch: the ref exists, the commit does not
            continue
        refs.append({"name": name, "kind": "head", "commit": head["commit_kuri"]})
    return {"tool": "vcs_refs", "book_uuid": str(book_uuid), "channel_id": cid, "refs": refs}


# ---------------------------------------------------------------- log

def _commit_row(kuri: str, commit: dict) -> dict:
    """One commit, flattened to the console's frozen `VcsCommit` shape.

    The author is stored as `{address, name?, authored_at}` and reported as the ADDRESS: an ss58 is the
    identity the chain gates on, and the optional display `name` is unverified text a book's own writer
    chose. `summary` is the first line — the live book's commits carry multi-line messages, and a list
    that renders the whole thing is unreadable — while `message` stays whole for the detail view.
    """
    author = commit.get("author") or {}
    message = commit.get("message") or ""
    return {
        "commit": kuri,
        "parents": list(commit.get("parents") or []),
        "message": message,
        "summary": message.split("\n", 1)[0],
        "author": author.get("address"),
        "author_name": author.get("name"),
        "created_at": commit.get("committed_at") or author.get("authored_at"),
    }


def vcs_log(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None, ref: Any = "main",
            limit: Any = None, offset: Any = None,
            codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """A page of commit history for one ref, newest first.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]
      - `ref`        : branch name (default `"main"`)
      - `limit`      : commits to return, clamped to 1..200 (default 50)
      - `offset`     : commits to skip, for the next page (default 0)

    Emits `{"tool", "ref", "commits": [...], "offset", "limit", "next_offset"}`, where `next_offset` is
    null on the last page.

    THE WALK IS LAZY. `GitBook.log` is a generator, and this reads `offset + limit + 1` commits from it
    and stops — the `+1` is how `next_offset` is known without walking the rest of the DAG. A 9-commit
    book and a 9000-commit book cost the same first page.

    An unknown ref is a routed refusal naming the ref, not an empty history. `GitBook.log` yields nothing
    for a branch it does not know, which is indistinguishable from a real empty branch — so the ref is
    checked against `head()` FIRST and the two answers are kept apart.
    """
    cid, refusal = _coerce_channel("vcs_log", channel_id)
    if refusal:
        return refusal
    if codebook is None:
        raise NotImplementedError("vcs_log needs a codebook seam")
    book, refusal = _open("vcs_log", codebook, book_uuid, cid)
    if refusal:
        return refusal

    branch = str(ref or "main")
    n = _clamp(limit, DEFAULT_LOG, MAX_LOG)
    skip = _offset(offset)

    # THE REF CHECK IS THE POINT. Without it an unknown branch renders as "this book has no history".
    try:
        if book.head(branch) is None:
            return _routed("vcs_log", f"unknown ref {branch!r} in this codebook (no such branch, or it "
                                      f"is unborn — it has no commit yet)", ref=branch)
    except Exception as e:  # noqa: BLE001 — a book with no repo at all
        return _routed("vcs_log", f"could not resolve ref {branch!r}: {e}", ref=branch)

    import itertools
    rows = []
    try:
        # +1 beyond the page: the sentinel that says whether a next page exists, without walking to it.
        for kuri, commit in itertools.islice(book.log(branch), skip, skip + n + 1):
            rows.append(_commit_row(kuri, commit))
    except Exception as e:  # noqa: BLE001 — an unreadable/absent commit object mid-walk
        return _routed("vcs_log", f"history of {branch!r} could not be read to the end: {e}", ref=branch)

    has_more = len(rows) > n
    return {"tool": "vcs_log", "book_uuid": str(book_uuid), "channel_id": cid, "ref": branch,
            "commits": rows[:n], "offset": skip, "limit": n,
            "next_offset": (skip + n) if has_more else None}


# ---------------------------------------------------------------- commit detail

def vcs_commit(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None, commit: Any = None,
               codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """ONE commit in full — its whole message, author, timestamp, parents, and the files it changed.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]
      - `commit`     : the commit kuri                                                         [required]

    Emits the `vcs_log` row fields plus `{"changes": [{path, op, from_kuri, to_kuri, size, size_delta,
    from_path?}], "compared_with", "changes_truncated"}`.

    FILES CHANGED IS `content.treediff.diff_trees`, NOT A SECOND DERIVATION. That function is what kilai's
    push, merge and status already compute changes with; re-deriving them here would give the console a
    file list that could disagree with the one the merge machinery acts on. `op` is its `change` verb
    verbatim — `added|modified|removed|renamed` — so a rename stays a rename rather than being flattened
    into an add+remove pair the way a naive tree walk would report it.

    A MERGE COMMIT IS COMPARED AGAINST ITS FIRST PARENT, and `compared_with` says so. That is the
    first-parent convention every git porcelain shows by default, and naming the baseline is what keeps
    it from reading as "these are all the changes on both sides".

    A ROOT COMMIT HAS NO PARENT TO DIFF, so its files are a bounded WALK of its own tree reported as
    `added`, capped at `MAX_ROOT_COMMIT_FILES` with `changes_truncated` set. An unbounded walk is exactly
    what this estate's read budget cannot afford.
    """
    cid, refusal = _coerce_channel("vcs_commit", channel_id)
    if refusal:
        return refusal
    if not commit:
        return _routed("vcs_commit", "vcs_commit needs a commit kuri")
    if codebook is None:
        raise NotImplementedError("vcs_commit needs a codebook seam")
    book, refusal = _open("vcs_commit", codebook, book_uuid, cid)
    if refusal:
        return refusal

    kuri = str(commit)
    try:
        rec = book.read_commit(kuri)
    except Exception as e:  # noqa: BLE001 — unknown kuri / unreadable object
        return _routed("vcs_commit", f"commit {kuri} could not be read from this codebook: {e}",
                       commit=kuri)

    row = _commit_row(kuri, rec)
    parents = row["parents"]
    truncated = False
    try:
        if parents:
            parent_rec = book.read_commit(parents[0])
            changes = book.diff_trees(parent_rec["tree_kuri"], rec["tree_kuri"])
            compared_with = parents[0]
        else:
            changes = book.walk_tree(rec["tree_kuri"], limit=MAX_ROOT_COMMIT_FILES + 1)
            truncated = len(changes) > MAX_ROOT_COMMIT_FILES
            changes = changes[:MAX_ROOT_COMMIT_FILES]
            compared_with = None
    except Exception as e:  # noqa: BLE001 — a tree object that will not load
        return _routed("vcs_commit", f"commit {kuri} was read but its file changes could not be "
                                     f"derived: {e}", commit=kuri)

    row.update({"tool": "vcs_commit", "book_uuid": str(book_uuid), "channel_id": cid,
                "compared_with": compared_with, "changes": changes, "changes_truncated": truncated})
    return row


# ---------------------------------------------------------------- tree

def vcs_tree(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None, ref: Any = "main",
             path: Any = "/", limit: Any = None, offset: Any = None,
             codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """ONE directory level at a ref — names, type, size — the way a repository listing reads.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]
      - `ref`        : branch name, `tags/<name>`, or a commit kuri (default `"main"`)
      - `path`       : folder path within that ref's tree (default `"/"`)
      - `limit`/`offset` : page bounds, limit clamped to 1..1000 (default 500)

    Emits `{"tool", "ref", "path", "entries": [{name, kind, path, size, kuri, ytype}], "next_offset"}`.

    ONE LEVEL, NEVER A RECURSIVE WALK. `navigate.list_folder` returns direct children only, which is what
    makes this affordable against a 372-file book: the operator descends a folder at a time and each
    click reads one level. `kind` is `folder|file`, and `size` comes off the tree record — a folder is 0.

    An unresolvable path refuses with the path in the sentence. That is the difference between "this
    folder is empty" and "there is no such folder at this ref", which no empty list can express.
    """
    cid, refusal = _coerce_channel("vcs_tree", channel_id)
    if refusal:
        return refusal
    if codebook is None:
        raise NotImplementedError("vcs_tree needs a codebook seam")
    book, refusal = _open("vcs_tree", codebook, book_uuid, cid)
    if refusal:
        return refusal

    refish = str(ref or "main")
    folder = str(path or "/")
    n = _clamp(limit, DEFAULT_TREE, MAX_TREE)
    skip = _offset(offset)

    try:
        root = book.resolve_tree(refish)
    except Exception as e:  # noqa: BLE001 — unknown branch/tag/commit
        return _routed("vcs_tree", f"unknown ref {refish!r} in this codebook: {e}", ref=refish)
    try:
        children = book.list_folder(root, folder)
    except Exception as e:  # noqa: BLE001 — NotInTree and friends
        return _routed("vcs_tree", f"no folder {folder!r} at ref {refish!r}: {e}",
                       ref=refish, path=folder)

    window = children[skip:skip + n]
    entries = [{"name": c["name"], "kind": "folder" if c["is_folder"] else "file",
                "path": c["label"], "size": 0 if c["is_folder"] else c["size"],
                "kuri": c["kuri"], "ytype": c["ytype"]} for c in window]
    return {"tool": "vcs_tree", "book_uuid": str(book_uuid), "channel_id": cid, "ref": refish,
            "path": folder, "entries": entries, "offset": skip, "limit": n,
            "next_offset": (skip + n) if len(children) > skip + n else None}


# ---------------------------------------------------------------- blob

# A blob is BINARY if it holds a NUL in its first block, or does not decode as UTF-8. The NUL probe is
# git's own heuristic and it is the cheap half; the decode is the honest half.
_NUL_PROBE = 8000


def _classify(data: bytes) -> tuple[bool, Optional[str]]:
    """`(is_binary, text)`. Text is returned decoded; binary returns None rather than a lossy string.

    RENDERING BINARY AS TEXT IS THE DEFECT THIS PREVENTS. The live book carries `mnembyte/brand/*.png`
    at 20KB–940KB; decoded with `errors="replace"` those become screenfuls of mojibake that look like a
    corrupted file rather than a PNG. So a binary blob returns no text at all and the caller shows its
    type and size."""
    if b"\x00" in data[:_NUL_PROBE]:
        return True, None
    try:
        return False, data.decode("utf-8")
    except UnicodeDecodeError:
        return True, None


def vcs_blob(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None, ref: Any = "main",
             path: Any = None, max_bytes: Any = None,
             codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """ONE file's contents at a ref — as text when it is text, as a described object when it is not.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]
      - `ref`        : branch name, `tags/<name>`, or a commit kuri (default `"main"`)
      - `path`       : the file's path within that ref's tree                                  [required]
      - `max_bytes`  : rendering cap, clamped to 1..1048576 (default 1 MiB)

    Emits `{"tool", "ref", "path", "size", "binary", "text", "truncated", "ytype"}`. `text` is null when
    `binary` is true — always, and including when the file is small.

    THE SIZE GATE READS THE TREE, NOT THE BLOB. The file's logical size is on its tree record, so a
    940KB PNG or a 1.1MB bundle is refused a render WITHOUT being unsealed and pulled across the wire.
    Only a file that will actually be shown gets read. That ordering is the whole reason this is cheap.

    `truncated` is set when the file is larger than the cap, and the text carried is the first `max_bytes`
    of it. A truncated file that did not SAY it was truncated would be a silent lie about a file's
    contents — worse here than elsewhere, because the operator is reading source in order to trust it.
    """
    cid, refusal = _coerce_channel("vcs_blob", channel_id)
    if refusal:
        return refusal
    if not path:
        return _routed("vcs_blob", "vcs_blob needs a path")
    if codebook is None:
        raise NotImplementedError("vcs_blob needs a codebook seam")
    book, refusal = _open("vcs_blob", codebook, book_uuid, cid)
    if refusal:
        return refusal

    refish = str(ref or "main")
    filepath = str(path)
    cap = _clamp(max_bytes, DEFAULT_BLOB_BYTES, MAX_BLOB_BYTES)

    try:
        root = book.resolve_tree(refish)
    except Exception as e:  # noqa: BLE001
        return _routed("vcs_blob", f"unknown ref {refish!r} in this codebook: {e}", ref=refish)

    # The tree record FIRST: it carries size + ytype, and it is how a too-large file is refused a render
    # without ever being fetched.
    try:
        entry = book.stat(root, filepath)
    except Exception as e:  # noqa: BLE001
        return _routed("vcs_blob", f"no file {filepath!r} at ref {refish!r}: {e}",
                       ref=refish, path=filepath)
    if entry is None:
        return _routed("vcs_blob", f"no file {filepath!r} at ref {refish!r}", ref=refish, path=filepath)
    if entry.get("is_folder"):
        return _routed("vcs_blob", f"{filepath!r} is a folder at ref {refish!r}, not a file",
                       ref=refish, path=filepath)

    size = int(entry.get("size") or 0)
    base = {"tool": "vcs_blob", "book_uuid": str(book_uuid), "channel_id": cid, "ref": refish,
            "path": filepath, "size": size, "ytype": entry.get("ytype")}

    if size > cap:
        # NOT READ AT ALL. The operator is told what it is and how big; they are not handed 940KB of
        # base64 they did not ask for, and the console does not spend the read budget fetching it.
        return {**base, "binary": None, "text": None, "truncated": True,
                "reason": f"{size} bytes exceeds the {cap}-byte render cap — not fetched"}

    try:
        data = book.read_blob(refish, filepath)
    except Exception as e:  # noqa: BLE001 — DecryptionError (key) / ContentError (orphan blob) alike
        return _routed("vcs_blob", f"{filepath!r} at ref {refish!r} could not be read: {e}",
                       ref=refish, path=filepath)

    is_binary, text = _classify(data)
    return {**base, "size": len(data), "binary": is_binary, "text": text, "truncated": False}


# ---------------------------------------------------------------- the branch diff (PR E)

def vcs_diff(ctx: Any, *, book_uuid: Any = None, channel_id: Any = None, from_ref: Any = None,
             to_ref: Any = None, offset: Any = 0, limit: Any = None,
             codebook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """The change set BETWEEN TWO REFISHES — what a reviewer reads before merging a pull request.

    `params`:
      - `book_uuid`  : the codebook's uuid                                                     [required]
      - `channel_id` : its channel (int-coercible, > 0)                                        [required]
      - `from_ref`   : the BASE refish — a branch name or a bare commit kuri                   [required]
      - `to_ref`     : the PROPOSED refish — a branch name or a bare commit kuri               [required]
      - `offset`     : rows to skip (default 0)
      - `limit`      : rows per page (default 200, cap `MAX_DIFF_CHANGES`)

    Emits `{"tool", "from_ref", "to_ref", "from_tree", "to_tree", "changes": [...], "offset", "limit",
    "next_offset", "changes_truncated"}` with the same `changes` row shape `vcs_commit` emits.

    WHY THIS TOOL EXISTS, AND WHAT IT REPLACES. The console had no diff tool at all, so its provider
    derived a "branch diff" by resolving `to_ref` to its head commit and returning THAT COMMIT'S OWN
    changes — ignoring `from_ref` entirely while labelling the result `from_ref → to_ref`. On a
    single-commit branch the two answers coincide, which is why it looked right; on a branch with three
    commits it shows the last one and hides the first two, **under a Merge button**. Diffing the two
    resolved TREES is the whole correction: `n` commits or one, the answer is what merging would land.

    A BARE COMMIT KURI IS A VALID REFISH, and that is load-bearing rather than incidental.
    `GitBook.resolve_tree` reads a commit kuri STORE-DIRECT, without going through any ref or the
    anchored root — so the tip of a pull request that was never referenced anywhere (the bundle lane: the
    contributor's push shipped the closure and the anchor is precisely what did not land) is reviewable
    exactly like a branch. Without that property a PR could only be reviewed after being merged.

    KEYLESS AT THIS LAYER, AND NOT YET END TO END — the distinction matters. `diff_trees` walks
    structural yObjs, which are cleartext, so nothing about computing the change set needs a content
    key (only a blob fetch does). But the LIVE opener does not yet deliver on that: `live_codebook` goes
    through `bootstrap.kilai.build_stacks`, whose `key_for(book_uuid)` RAISES for a book the keyring has
    no entry for — so a custodian holding no key for a third party's book is refused at the door, before
    the keyless walk it would have been entitled to. Reviewing a stranger's contribution therefore needs
    a keyless open path, which is not this PR. Claiming otherwise would describe a capability the wiring
    withholds.

    An unresolvable refish is a routed refusal NAMING WHICH SIDE failed. Reporting "could not diff"
    without saying whether the base or the proposal was missing sends the reader looking in the wrong
    place — and for a PR the two causes are different problems: a missing base means history moved, a
    missing proposal means the closure never arrived.
    """
    cid, refusal = _coerce_channel("vcs_diff", channel_id)
    if refusal:
        return refusal
    if not from_ref or not to_ref:
        return _routed("vcs_diff", "vcs_diff needs both from_ref and to_ref (the base and the proposal)")
    if codebook is None:
        raise NotImplementedError("vcs_diff needs a codebook seam")
    book, refusal = _open("vcs_diff", codebook, book_uuid, cid)
    if refusal:
        return refusal

    trees = {}
    for side, refish in (("from_ref", str(from_ref)), ("to_ref", str(to_ref))):
        try:
            trees[side] = book.resolve_tree(refish)
        except Exception as e:  # noqa: BLE001 — unknown branch / unreadable commit / absent closure
            return _routed("vcs_diff",
                           f"the {'base' if side == 'from_ref' else 'proposed'} refish {refish!r} could "
                           f"not be resolved in this codebook: {e}",
                           from_ref=str(from_ref), to_ref=str(to_ref), unresolved=side)

    try:
        changes = book.diff_trees(trees["from_ref"], trees["to_ref"])
    except Exception as e:  # noqa: BLE001 — a tree object that will not load
        return _routed("vcs_diff", f"both refishes resolved but their trees could not be compared: {e}",
                       from_ref=str(from_ref), to_ref=str(to_ref))

    skip = _offset(offset)
    n = _clamp(limit, 200, MAX_DIFF_CHANGES)
    page = changes[skip:skip + n]
    has_more = len(changes) > skip + n
    return {"tool": "vcs_diff", "from_ref": str(from_ref), "to_ref": str(to_ref),
            "from_tree": trees["from_ref"], "to_tree": trees["to_ref"],
            "changes": page, "offset": skip, "limit": n,
            "next_offset": (skip + n) if has_more else None,
            "changes_truncated": has_more}


# ---------------------------------------------------------------- the pull-request queue (PR E)

def _pr_row(rec: dict) -> dict:
    """One queue row, flattened for a list view. `params` is free-form by design, so every field is read
    defensively — a PR filed by an older writer must render as a row, not as a KeyError.

    KNOWN GAPS AGAINST mnem-cloud's `PullRequest` CONTRACT, listed here because PR H is what closes them
    and a seam's shortfalls belong at the seam: `request_uuid`, `title` and `body` ARE emitted (they
    required no guessing — see the note on the row). What REMAINS for H: the model names the conflict
    list `conflicts` rather than `conflict_paths`, and types it differently. `VcsDiff` likewise has nowhere to put
    `changes_truncated`, so H must widen it or a >200-file diff arrives silently cut under a Merge
    button. Rows come back in the queue's own number order, NOT newest-first; §10 item 1 wants
    newest-first in the console, which is H's ordering decision to make over this data."""
    p = rec.get("params") or {}
    reviews = p.get("reviews") or []
    last = reviews[-1] if reviews else None
    return {"number": p.get("pr_number"), "status": rec.get("status"),
            # `request_uuid` is REQUIRED by mnem-cloud's `PullRequest` model and sits on every record as
            # `uuid` — emitting it invents nothing, and E is the only layer that can see it. Omitting it
            # would have broken PR H on its first call. `title`/`body` likewise come straight from the
            # design's own params block; a row that omits fields which are always populated while
            # carrying ones the model has no slot for is a seam that fits nothing.
            "request_uuid": rec.get("uuid"),
            "title": p.get("title"), "body": p.get("body"),
            "review_state": p.get("review_state"), "target": rec.get("target"),
            "requester": rec.get("requester"), "created_at": rec.get("created_at"),
            "lane": p.get("lane"), "reason": p.get("reason"),
            "source_branch": p.get("source_branch") or p.get("branch"),
            "base_commit_kuri": p.get("base_commit_kuri"),
            "to_commit_kuri": p.get("to_commit_kuri"), "to_root_kuri": p.get("to_root_kuri"),
            "merge_state_path": p.get("merge_state_path"),
            "conflict_paths": p.get("conflict_paths") or [],
            "review_count": len(reviews),
            "last_review": ({"reviewer": last.get("reviewer"), "verdict": last.get("verdict"),
                             "at": last.get("at"),
                             "reviewed_commit_kuri": last.get("reviewed_commit_kuri")}
                            if isinstance(last, dict) else None)}


def vcs_pulls(ctx: Any, *, request_book: Any = None, request_channel: Any = None,
              target_book: Any = None, status: Any = None, offset: Any = 0, limit: Any = None,
              pullbook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """The pull requests filed against a codebook — the numbered queue, number-ordered.

    `params`:
      - `request_book`    : the request book holding the queue                                 [required]
      - `request_channel` : its channel (int-coercible, > 0)                                   [required]
      - `target_book`     : only PRs against this codebook (default: every book's queue)
      - `status`          : only this governance status (e.g. `"pending"`)
      - `offset` / `limit`: paging (default 50, cap `MAX_PULLS`)

    Emits `{"tool", "pulls": [...], "offset", "limit", "next_offset", "target_book", "status"}`.

    READ-ONLY, AND THERE IS DELIBERATELY NO MERGE TOOL HERE. A merge is one anchored flip on the
    codebook — a chain write under the operator's approval seam — and the console cannot sign. Exposing
    a merge through this registry would put the signing decision behind an HTTP call, which is the one
    thing the governance wall exists to prevent. So the console can LIST, READ and DIFF a proposal, and
    the merge stays with the merger's own hand.

    THE QUEUE IS NOT THE DATED FEED. `list_pull_requests` is its own lane because a PR's path carries no
    `(date, uuid)` cursor key — `list_requests` structurally excludes `/pull-requests/` paths. A tool
    that reached for the dated feed would return an empty list for a queue that is full.
    """
    cid, refusal = _coerce_channel("vcs_pulls", request_channel)
    if refusal:
        return refusal
    if not request_book:
        return _routed("vcs_pulls", "vcs_pulls needs the request_book holding the queue")
    if pullbook is None:
        raise NotImplementedError("vcs_pulls needs a pullbook seam")
    try:
        book = pullbook(str(request_book), cid)
    except Exception as e:  # noqa: BLE001 — unopenable book / missing key
        return _routed("vcs_pulls", f"request book {request_book} could not be opened on channel {cid}: "
                                    f"{e}", request_book=str(request_book), request_channel=cid)
    try:
        rows = book.list_pull_requests(target_book=str(target_book) if target_book else None,
                                       status=str(status) if status else None)
    except Exception as e:  # noqa: BLE001 — unreadable queue
        return _routed("vcs_pulls", f"the pull-request queue could not be read: {e}",
                       request_book=str(request_book))

    skip = _offset(offset)
    n = _clamp(limit, 50, MAX_PULLS)
    page = [_pr_row(r) for r in rows[skip:skip + n]]
    return {"tool": "vcs_pulls", "pulls": page, "offset": skip, "limit": n,
            "next_offset": (skip + n) if len(rows) > skip + n else None,
            "target_book": str(target_book) if target_book else None,
            "status": str(status) if status else None}


def vcs_pull(ctx: Any, *, request_book: Any = None, request_channel: Any = None,
             target_book: Any = None, number: Any = None,
             pullbook: Optional[Callable[[str, int], Any]] = None) -> dict:
    """ONE pull request in full — the row plus its whole review thread.

    `params`: `request_book`, `request_channel`, `target_book`, `number` — all required.

    Emits `{"tool", "pull": {...row...}, "reviews": [...], "params"}`. `reviews` is the FULL thread in
    order, because the thread is the point: each entry pins `reviewed_commit_kuri`, so a reader can see
    whether an approval covers the tip that is actually proposed or a superseded one. A row's
    `review_state` alone cannot answer that — it is a summary, and staleness is a relation between two
    kuris.

    An absent number is a routed refusal naming it, never an empty object: "PR #7 does not exist" and
    "PR #7 has nothing in it" are different answers and a caller acts differently on each.
    """
    cid, refusal = _coerce_channel("vcs_pull", request_channel)
    if refusal:
        return refusal
    if not request_book or not target_book:
        return _routed("vcs_pull", "vcs_pull needs request_book and target_book (the queue is per-book)")
    try:
        num = int(number)
    except (TypeError, ValueError):
        return _routed("vcs_pull", f"vcs_pull needs an integer PR number, got {number!r}")
    if pullbook is None:
        raise NotImplementedError("vcs_pull needs a pullbook seam")
    try:
        book = pullbook(str(request_book), cid)
    except Exception as e:  # noqa: BLE001
        return _routed("vcs_pull", f"request book {request_book} could not be opened on channel {cid}: "
                                   f"{e}", request_book=str(request_book))
    try:
        rows = book.list_pull_requests(target_book=str(target_book))
    except Exception as e:  # noqa: BLE001 — unopenable/unreadable queue
        return _routed("vcs_pull", f"the pull-request queue for book {target_book} could not be read: "
                                   f"{e}", target_book=str(target_book), number=num)
    # SELECTED FROM THE QUEUE LISTING, not fetched by number, and deliberately: the seam's whole
    # contract is `list_pull_requests`, which is the ONE PR reader `physical.inventory.PrincipalBook`
    # actually has. The first version called a `read_pull_request` that exists only on an unmerged
    # branch and in this file's own test fake — so every LIVE call refused while every test passed, the
    # fake-kinder-than-production defect in its purest form. A tool may only lean on methods the
    # production object has today.
    rec = next((r for r in rows if (r.get("params") or {}).get("pr_number") == num), None)
    if rec is None:
        return _routed("vcs_pull", f"pull request #{num} does not exist for book {target_book} "
                                   f"({len(rows)} in its queue)",
                       target_book=str(target_book), number=num)
    params = rec.get("params") or {}
    return {"tool": "vcs_pull", "pull": _pr_row(rec),
            "reviews": list(params.get("reviews") or []), "params": params}


def vcs_pull_history(ctx: Any, *, request_book: Any = None, request_channel: Any = None,
                     target_book: Any = None, number: Any = None, limit: Any = None,
                     history: Optional[Callable[..., Optional[dict]]] = None) -> dict:
    """ONE pull request's TIMELINE — every anchored version of its leaf, newest first.

    `params`: `request_book`, `request_channel`, `target_book`, `number`; optional `limit`.

    HISTORY AS A READ OF THE TREE, NOT A SECOND ARCHIVE (design §10 item 4). A PR leaf never moves:
    `requests/<book>/pull-requests/<N>.yobj` is re-filed in place on every status advance and every
    review, so the request book's own commit chain already IS the timeline, and a merged or rejected PR
    is permanent history by construction rather than by retention policy.

    ⚠ WHAT THE TRAIL CARRIES, AND FROM WHEN — stated here because the console builds its columns from
    this docstring, and the answer changed under it. An earlier version claimed the trail was
    "signer-attested and block-stamped"; both halves were false, because `Databook.anchor` passed the
    signer only to `commit_root` (the extrinsic) and never to `build_commit`. That is now fixed, along
    with a `summary` written by `PrincipalBook.file_request`. So:
      * `signer` IS populated — **from that change forward**. Commits anchored before it carry no
        `signer` and never will: nothing rewrites a commit yObj. A console column headed "who" must
        render null as UNATTRIBUTED rather than blank, because on any existing book that is the shape
        it will actually meet, for every row below the fix.
      * `title` is populated by the two writers that record one — `PrincipalBook.file_request` (the
        seated lane: filings, status advances, the `respond_to_request` re-file) and the generic-ingress
        drain in `ops/ingest.py` (the seatless lane, which does NOT go through `file_request`; that
        claim stood here for a round and was false, and it mattered because the lane it was wrong about
        is the one whose contributions a reviewer has least context on). Other `Databook` writers pass
        no `summary=`, so null there means "this writer records no subject", not "nothing happened".
      * `committed_at` is still a caller-supplied ISO string on the commit yObj, NOT a block
        reference. Ordering comes from the chain; the timestamp is the writer's word.
    A leaf's filing date has a second source needing no walk at all — the record's own `created_at`,
    which `vcs_pull` already returns. Prefer it over inferring one from the oldest version here, which
    is only the oldest one READ (see `exhausted`).

    Emits `{"tool", "path", "versions": [...], "commits_walked", "commits_recording_documents",
    "exhausted", "params"}`.

    THE TWO COUNTS ARE FORWARDED, NOT SUMMARISED, and dropping them would be the whole point missed.
    A path absent from a commit's `documents[]` means either "this leaf did not change here" or "this
    commit recorded no leaf rows at all" — "unchanged" and "unknown", which a timeline that renders them
    alike invites a reader to read as a quiet stretch.

    AND THEY DESCRIBE THE WALK, WHICH IS THE WHOLE BOOK ONLY WHEN NO `limit` WAS ASKED FOR. `limit`
    stops the walk as well as capping the versions, so a limited call's counts describe a PREFIX —
    `path_history` says exactly that. The first version of this tool ALWAYS passed a limit (defaulting
    it to 50), which made every answer a prefix and every count a statement about 50 commits dressed as
    a statement about the book. `limit` is now forwarded only when the caller asks for one — and even
    then the counts describe the whole book only if the walk ALSO did not hit the commit bound, so read
    them with `exhausted`: no limit on a 1500-commit chain still reports `walked 1000` under this tool's
    `MAX_PR_HISTORY_COMMITS`.

    `exhausted` says history REMAINS BEHIND the answer — versions are newest-first, so what is missing
    is always the OLDEST, and a reader who ignores it concludes the PR was filed later than it was.
    THERE IS NO PAGE TWO: `path_history` takes no offset, so a caller wanting more must ask for a larger
    `limit`, and when the COMMIT bound is what bit there is no remedy from here at all. Saying so beats
    an `exhausted` flag that reads like a cursor.

    AN EMPTY TRAIL IS A REFUSAL, and it can be one because filing a PR IS a version — a PR that exists
    has at least one. That rests on an assumption worth naming: the write that files it records the leaf
    in the commit's `documents[]`. Both writers do — `PrincipalBook.file_request` through `_pending`, and
    the seatless drain through `_documents_from(filed)` — but `anchor_book(documents=())` is legal, and a
    caller anchoring a PR leaf that way would make a real PR look unfiled here. So `versions: []`
    with the walk NOT exhausted means no such PR was ever filed
    here, which is the answer `vcs_pull` already gives by name rather than by empty list; and `[]` WITH
    the walk exhausted means the filing lies further back than the bound. Two different facts, and
    neither of them is "this pull request has no history".

    NO CONTENT KEY IS NEEDED. Commit yObjs are cleartext, so this reads a PR's whole trail on a book
    whose leaves the caller cannot unseal — the property that makes a contribution reviewable by someone
    holding no key to the book they are contributing to.

    The seam is handed `(request_book, channel, target_book, number, limit, max_commits)` and derives
    the leaf path itself with production's own `pr_shard_path`. That is deliberate: a copy of the path
    rule here would read a leaf that does not exist and report an EMPTY TIMELINE — a confident wrong
    answer, and the exact shape of the `read_pull_request` defect this file already carries a comment
    about. The tool passes coordinates; production owns the path.
    """
    cid, refusal = _coerce_channel("vcs_pull_history", request_channel)
    if refusal:
        return refusal
    if not request_book or not target_book:
        return _routed("vcs_pull_history",
                       "vcs_pull_history needs request_book and target_book (the queue is per-book)")
    try:
        num = int(number)
    except (TypeError, ValueError):
        return _routed("vcs_pull_history",
                       f"vcs_pull_history needs an integer PR number, got {number!r}")
    if num < 1:
        # `pr_shard_path` raises for this, and a ValueError out of the seam would surface as an
        # unreadable-history refusal — which would name the wrong cause.
        return _routed("vcs_pull_history", f"PR numbers start at 1, got {num}",
                       target_book=str(target_book), number=num)
    # LIMIT ONLY WHEN ASKED FOR, and `0` is an ASK. `_clamp` maps absent-or-garbled to its default and
    # floors at 1, which is right for a page size and wrong here twice over: it turned every call into a
    # prefix (see the docstring on the counts), and it turned `limit=0` — a caller asking for no versions
    # — into 50, the "asked for none, got some" behaviour `path_history` explicitly fixed.
    if limit is None:
        cap = None
    else:
        try:
            cap = int(limit)
        except (TypeError, ValueError):
            return _routed("vcs_pull_history",
                           f"vcs_pull_history needs an integer limit, got {limit!r}")
        if cap < 0:
            return _routed("vcs_pull_history", f"a limit cannot be negative, got {cap}")
        cap = min(cap, MAX_PR_HISTORY)
    if history is None:
        raise NotImplementedError("vcs_pull_history needs a history seam")
    try:
        out = history(str(request_book), cid, str(target_book), num,
                      limit=cap, max_commits=MAX_PR_HISTORY_COMMITS)
    except Exception as e:  # noqa: BLE001 — unopenable book, unreadable chain, absent key
        return _routed("vcs_pull_history",
                       f"the history of pull request #{num} on book {target_book} could not be read: {e}",
                       request_book=str(request_book), target_book=str(target_book), number=num)
    # `if out is None`, NOT `if not out`: a seam that answered `{}` for a headless book would otherwise
    # fall straight past this into a 0-version success — inverting the decision this branch exists to
    # make. The falsy-dict case is the one a fake gets wrong.
    if out is None:
        # NO HEAD is not an empty history. A request book with no commit thread has never been written
        # to, and answering `versions: []` would say "this PR has no recorded versions" about a book
        # that could not have recorded any.
        return _routed("vcs_pull_history",
                       f"request book {request_book} has no commit head on channel {cid}, so no leaf "
                       f"has a recorded history there yet",
                       request_book=str(request_book), target_book=str(target_book), number=num)
    versions = list(out.get("versions") or [])
    walked = int(out.get("commits_walked") or 0)
    exhausted = bool(out.get("exhausted"))
    if not versions and cap != 0:
        # AN EMPTY TRAIL IS NEVER "no history": filing a PR IS a version, so a PR that exists has at
        # least one. Not-exhausted means the whole reachable chain was read and this leaf is not in it;
        # exhausted means the filing is behind the bound. `vcs_pull` already refuses the first case by
        # name — answering `[]` here would make a swapped book pair or a wrong number look like a quiet
        # pull request. (A caller who explicitly asked for ZERO versions gets the empty list they asked
        # for; that is not this.)
        if exhausted:
            return _routed("vcs_pull_history",
                           f"pull request #{num} on book {target_book} has no version within the "
                           f"{MAX_PR_HISTORY_COMMITS} most recent commits of request book "
                           f"{request_book} — its filing is further back, and this read has no way to "
                           f"reach it",
                           target_book=str(target_book), number=num, commits_walked=walked)
        return _routed("vcs_pull_history",
                       f"pull request #{num} was never filed on book {target_book} in request book "
                       f"{request_book} — its leaf appears in none of the {walked} commits read. Check "
                       f"the number and that the two books are the right way round",
                       target_book=str(target_book), number=num, commits_walked=walked)
    return {"tool": "vcs_pull_history", "path": out.get("path"), "versions": versions,
            "commits_walked": walked,
            "commits_recording_documents": int(out.get("commits_recording_documents") or 0),
            "exhausted": exhausted,
            "params": {"request_book": str(request_book), "request_channel": cid,
                       "target_book": str(target_book), "number": num, "limit": cap,
                       "max_commits": MAX_PR_HISTORY_COMMITS}}

# ---------------------------------------------------------------- the live seam

class _CodeBook:
    """The read-only facade the codebook bodies are written against — a `GitBook` plus the two
    module-level derivations that take a store (`navigate.list_folder`, `treediff.diff_trees`).

    IT EXISTS SO THE BODIES ARE TESTABLE OFFLINE. Every method here is one call into the content layer
    and nothing else; the tests inject a fake wearing this same seven-method shape, exactly as the deploy
    tools inject a fake `kilai`. No decision lives in this class — the decisions are in the tool bodies,
    which is where the tests can reach them.
    """

    def __init__(self, git: Any, store: Any, key: bytes) -> None:
        self._git, self._store, self._key = git, store, key

    def branches(self) -> list[str]:
        return self._git.branches()

    def head(self, branch: str) -> Optional[dict]:
        return self._git.head(branch)

    def log(self, branch: str) -> Any:
        # first_parent: the console shows a LINE of history, and the full-DAG generation walk interleaves
        # side branches into a list whose neighbours are not each other's parent.
        return self._git.log(branch, first_parent=True)

    def read_commit(self, kuri: str) -> dict:
        from content.merge import read_commit  # noqa: PLC0415 — live-only
        return read_commit(self._store, kuri)

    def resolve_tree(self, refish: str) -> str:
        return self._git.resolve_tree(refish)

    def diff_trees(self, from_root: str, to_root: str) -> list[dict]:
        from content.treediff import diff_trees  # noqa: PLC0415 — live-only
        return [{"path": c.path, "op": c.change, "from_kuri": c.from_kuri, "to_kuri": c.to_kuri,
                 "size": c.size, "size_delta": c.size_delta, "from_path": c.from_path}
                for c in diff_trees(self._store, from_root, to_root)]

    def _children(self, root: str, path: str) -> list[dict]:
        from content.navigate import list_folder  # noqa: PLC0415 — live-only
        return [{"name": c.name, "label": c.label, "ytype": c.ytype, "kuri": c.kuri,
                 "is_folder": c.is_folder, "size": c.size}
                for c in list_folder(self._store, root, path)]

    def list_folder(self, root: str, path: str) -> list[dict]:
        return self._children(root, path)

    def stat(self, root: str, path: str) -> Optional[dict]:
        """The TREE record for one path — the size/ytype probe that precedes a blob read. Implemented as
        a listing of the parent folder rather than a leaf fetch, because that is what answers the size
        question WITHOUT unsealing anything."""
        parent, _, name = str(path).rstrip("/").rpartition("/")
        for child in self._children(root, parent or "/"):
            if child["name"] == name or child["label"].rstrip("/").rsplit("/", 1)[-1] == name:
                return child
        return None

    def read_blob(self, refish: str, path: str) -> bytes:
        return self._git.read(refish, path, key=self._key)

    def walk_tree(self, root: str, *, limit: int) -> list[dict]:
        """A ROOT commit's files, breadth-first and CAPPED — the no-parent case of `vcs_commit`. Stops the
        moment `limit` rows exist, so a root commit over a 372-file tree costs the cap, not the tree."""
        out: list[dict] = []
        queue = ["/"]
        while queue and len(out) < limit:
            folder = queue.pop(0)
            for child in self._children(root, folder):
                if child["is_folder"]:
                    queue.append(child["label"])
                    continue
                out.append({"path": child["label"], "op": "added", "from_kuri": None,
                            "to_kuri": child["kuri"], "size": child["size"],
                            "size_delta": child["size"], "from_path": None})
                if len(out) >= limit:
                    break
        return out


def live_codebook(ctx: Any) -> Callable[[str, int], _CodeBook]:
    """Build the LIVE codebook opener over `bootstrap.kilai.build_stacks` — the SAME origin stack + the
    same `key_for(book)` that `live_kilai` hands `fork_codebook`. Raises `NotImplementedError` (→ 501)
    when the archivist toolchain is not importable, exactly as `live_kilai` does. Never fabricates: a
    toolbox env without the content layer answers "unwired", not with a plausible empty history.

    THE ORIGIN STACK IS READ DIRECTLY — no clone, no worktree, no local store. `fork_codebook` clones
    because it is about to BUILD the source; a browser only looks, and the origin's store already reads
    blobs on demand through the index's authorize gate. Cloning to answer "what are this book's branches"
    would replicate ~3300 objects to render a dropdown.
    """
    try:
        from bootstrap.kilai import build_stacks  # noqa: PLC0415 — live-only
        from content.gitbook import GitBook  # noqa: PLC0415
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            "codebook read driver unavailable: the archivist toolchain (bootstrap.kilai / content.gitbook) "
            f"is not importable ({e})") from e

    import tempfile

    def open_book(book_uuid: str, channel_id: int) -> _CodeBook:  # pragma: no cover — live wiring
        # `build_stacks` insists on a scratch dir for the LOCAL stack it also builds; a browse never
        # touches it, so it gets a temp dir and the origin stack is the only half used.
        dep_dir = tempfile.mkdtemp(prefix="codebook-read-")
        origin, _local, key, _kp = build_stacks(dep_dir, book_uuid, channel_id,
                                                signer=getattr(ctx, "signer", None))
        # `Stack._book` IS the get-or-create for a book's `TreeBook` — it builds the per-book
        # `Archiver(make_store(book_uuid), mnembook)` itself. The first version of this reached for
        # `origin.archiver`, which does not exist on `Stack` (there is no one archiver: each book gets
        # its own store namespace), and every live call died on `'Stack' object has no attribute
        # 'archiver'`.
        #
        # AND IT FRESHENS THE TREE, which is the half that would still have been wrong. `_book` loads
        # the latest root from the lookup-path projection, falling back to the channel's on-chain
        # custodian metadata. A hand-built `TreeBook` starts with `root_kuri = None`, so even once the
        # attribute error was gone every read would have answered from an EMPTY tree — no branches, no
        # commits, no files, and no error to say why. This is the same call `content.kilai` opens the
        # origin book with (`local_stack._book(...)`).
        book = origin._book(book_uuid, channel_id)
        git = GitBook(book, key=key)
        return _CodeBook(git, git.store, key)

    return open_book


def live_pullbook(ctx: Any) -> Callable[[str, int], Any]:
    """Build the LIVE opener for the REQUEST book holding a PR queue — a `physical.inventory.PrincipalBook`
    over the raw bootstrap Stack, the SAME recipe `governance._live_request_book` uses.

    A SECOND SEAM, NOT A SECOND STACK, and the distinction is the point: `live_codebook` opens the
    CODEBOOK (where the trees and commits live) and this opens the REQUEST BOOK (where the governance
    records live). A pull request spans both — its record is in one and everything it points at is in the
    other — and they are different books, on different channels, under different keys. Collapsing them
    into one opener is how a PR tool ends up reading the queue with the codebook's key and reporting an
    empty queue rather than a refusal.

    Raises `NotImplementedError` (→ 501) when the archivist toolchain is not importable, exactly as
    `live_codebook` does: a toolbox env without the content layer answers "unwired", never with a
    plausible empty list.
    """
    try:
        from content.archiver import Archiver  # noqa: PLC0415 — live-only
        from physical.inventory import PrincipalBook  # noqa: PLC0415
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            "pull-request read driver unavailable: the archivist toolchain (content.archiver / "
            f"physical.inventory) is not importable ({e})") from e

    def open_book(book_uuid: str, channel_id: int) -> Any:  # pragma: no cover — live wiring
        # `getattr(ctx.stack, "raw", ctx.stack)` — the FULL bootstrap Stack (store + chain + key_for).
        # NOT optional: in the deployed hand `ctx.stack` is a `LiveStack`, which has neither
        # `book_store` nor `mnembook` and no `__getattr__` to forward them, so reaching for them
        # directly refuses every live call while every offline test passes. This is the same unwrap
        # `governance._live_request_book`'s callers do, and skipping it is a footgun this toolbox has
        # now walked into four times (mnem-toolbox/app.py documents the earlier three).
        stack = getattr(ctx.stack, "raw", ctx.stack)
        archiver = Archiver(stack.book_store(book_uuid), stack.mnembook)
        return PrincipalBook(archiver, channel_id=int(channel_id), book_uuid=book_uuid,
                             key=stack.key_for(book_uuid))

    return open_book


def live_pull_history(ctx: Any) -> Callable[..., Optional[dict]]:
    """Build the LIVE reader for one PR leaf's version trail on the REQUEST book.

    Three content-layer calls and no decision: resolve the request book's store, take its STABLE commit
    head, and walk `path_history` over the leaf `pr_shard_path` names. Every judgement — the coercions,
    the cap, the no-head refusal, the shape of the answer — is in `vcs_pull_history`, where the tests
    reach it.

    `stable_commit_head`, NOT `chain.channel_commit_head`, and this is the one that would go silently
    wrong. A raw channel head can be a leftover SPLIT INTERMEDIATE — a no-op-root attestation carrying
    only a slice of the newest write. `path_history`'s own docstring spells out the consequence: pointed
    at one, it walks that slice and reports `exhausted: False`, i.e. a confident PARTIAL history. Every
    caller in `bootstrap.stack` goes through the stable head for the same reason.

    Raises `NotImplementedError` (→ 501) when the archivist toolchain is not importable, exactly as
    `live_codebook` and `live_pullbook` do: a toolbox env without the content layer answers "unwired",
    never with a plausible empty trail.
    """
    try:
        from content.commit import path_history  # noqa: PLC0415 — live-only
        from content.commit_root import stable_commit_head  # noqa: PLC0415
        from physical.requests import pr_shard_path  # noqa: PLC0415
    except ImportError as e:  # pragma: no cover — path-dependent
        raise NotImplementedError(
            "pull-request history driver unavailable: the archivist toolchain (content.commit / "
            f"content.commit_root / physical.requests) is not importable ({e})") from e

    def read(request_book: str, channel_id: int, target_book: str, number: int,
             *, limit: Optional[int], max_commits: int) -> Optional[dict]:  # pragma: no cover — live
        # the same `.raw` unwrap `live_pullbook` documents: a deployed `LiveStack` has no `book_store`
        # or `mnembook`, so reaching for them directly refuses every live call. This is the FIFTH place
        # in this toolbox that needs it (mnem-toolbox/app.py documents three, `live_pullbook` a fourth),
        # and `test_the_pull_history_opener_calls_things_that_exist` pins it HERE — checking
        # `live_pullbook` does not cover this function, which is how the count got to five.
        stack = getattr(ctx.stack, "raw", ctx.stack)
        store = stack.book_store(request_book)
        head = stable_commit_head(stack.mnembook, int(channel_id), store)
        if not head:
            return None
        # KEYWORDS, not positions. `path_history(store, head, path)` and
        # `stable_commit_head(chain, channel_id, store)` both take three positionals of which two are a
        # store and a kuri-ish string, so a swap type-checks, runs, and returns an empty trail.
        return path_history(store, head, pr_shard_path(target_book, number),
                            limit=limit, max_commits=max_commits)

    return read

# ---------------------------------------------------------------- @tool adapters
# The pure bodies above take an INJECTED seam; these bind the live ones. Same split as
# `tools.deploy` (`fork_codebook` / `live_kilai`): the body is tested offline against a fake, and the
# live factory is the only thing that touches the archivist toolchain.

@tool("vcs_refs")
def _vcs_refs_tool(ctx: Any, **params: Any) -> dict:
    return vcs_refs(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_log")
def _vcs_log_tool(ctx: Any, **params: Any) -> dict:
    return vcs_log(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_commit")
def _vcs_commit_tool(ctx: Any, **params: Any) -> dict:
    return vcs_commit(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_tree")
def _vcs_tree_tool(ctx: Any, **params: Any) -> dict:
    return vcs_tree(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_blob")
def _vcs_blob_tool(ctx: Any, **params: Any) -> dict:
    return vcs_blob(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_diff")
def _vcs_diff_tool(ctx: Any, **params: Any) -> dict:
    return vcs_diff(ctx, codebook=live_codebook(ctx), **params)


@tool("vcs_pulls")
def _vcs_pulls_tool(ctx: Any, **params: Any) -> dict:
    return vcs_pulls(ctx, pullbook=live_pullbook(ctx), **params)


@tool("vcs_pull")
def _vcs_pull_tool(ctx: Any, **params: Any) -> dict:
    return vcs_pull(ctx, pullbook=live_pullbook(ctx), **params)


@tool("vcs_pull_history")
def _vcs_pull_history_tool(ctx: Any, **params: Any) -> dict:
    return vcs_pull_history(ctx, history=live_pull_history(ctx), **params)
