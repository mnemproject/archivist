"""B6 — LOCAL commit tracking: *"what is newer, my draft or the chain?"* answered with NO network call.

The operator's directive: *"we can track the codebook and blockchain custodian metadata for the books from
index — once in a while locally and update the local book / store
`.mnem-archivist/commits/<archive_name>/commit.yobj` / easy to discover last updated — draft or onchain."*

So there are two clocks and one cache between them:

  - the CHAIN clock — a book's anchored `root_kuri`, published as the channel's custodian metadata and
    served by the index at `GET {index}/books/{uuid}/root_kuri`. That is the read this module uses, and it
    is sufficient for freshness (one root per book, one request). It is NOT the index's whole per-book read
    surface: `GET {index}/books/{uuid}/list` also exists (`services/index/index/app.py:207`), takes
    `?folder=`/`?prefix=` and paginates via `limit`/`cursor` → `next_cursor`, returning
    `{"book_uuid",…,"folder","next_cursor","entries":[{"path","kuri","is_folder"}]}` (verified live against
    `example-tenant-project`). What does NOT exist is an AGGREGATE/enumeration endpoint — there is no "list this
    archive's books" and no count API (a count means walking `list`), so the poller must still be HANDED
    its book list (see `discover_books`). `list` is not used here: comparing one root is strictly cheaper
    than walking a tree, and a root comparison is exactly the question being asked;
  - the LOCAL clock — the working tree's own root plus the origin root that tree is DESCENDED from, both
    obtained from `content.kilai.read_worktree_lineage` (the interface kilai owns). Emphatically NOT
    `kilai.json:known_root`: that is kilai's CAS base, it advances on `fetch()` without the local tree
    moving and is set to the LOCAL root after a landed push, so reading it as a lineage base INVERTS
    ahead/behind. See `content.kilai.KilaiOrigin` for the two bases and why they differ;
  - this record, `~/.mnem-archivist/commits/<archive_name>/commit.yobj`, which remembers the last thing
    each clock said and when. `commits/` sits TOP-LEVEL beside `prompts/`, NOT under an address: a draft
    can exist before any operator key is imported, and one poll of one index serves every address.

**This record is a CACHE and never the only copy of anything.** Every field in it is re-derivable:
`chain.*` from one `GET …/root_kuri`, `local.*` from the local tree + its `kilai.json`. `rm -rf` the whole
`commits/` tree and nothing authoritative is gone — re-polling from an operator address + an index URL
rebuilds it (pinned by `tests/test_commit_tracking.py::test_deleting_the_record_loses_nothing_recoverable`).
Consequences that are DESIGN, not accident:
  - nothing here is signed, sealed, or filed into a book — it is `.yobj`-SHAPED for the operator's tooling
    to read uniformly, but it is never anchored, so it needs no yType registration and no YIP;
  - the comparison is a pure function of the record: reading it costs no network, ever;
  - a MISSING record answers `NEVER_SEEN`, never `IN_SYNC`. Losing the cache must look like ignorance, not
    like agreement — that is the one failure mode this module exists to prevent.

The verdict vocabulary (`Freshness`) is deliberately wider than "ahead/behind". `local` vs `chain` alone
cannot say WHO advanced — two different roots is symmetric. Two facts from kilai break the symmetry: the
LINEAGE base (the origin root the local tree descends from) and the ORDERED list of origin roots the
worktree has observed. The order is load-bearing, because a root hash carries none: `chain != base` is
produced BOTH by "origin advanced past our base" and by "the index is LAGGING behind our base" (the state
right after a landed push), and those two demand opposite recovery actions.

    chain == local                              → IN_SYNC
    chain observed EARLIER than base            → LOCAL_AHEAD  (the index lags; our work is anchored)
    chain == base, local != base                 → LOCAL_AHEAD  (we committed locally; nothing anchored yet)
    local == base, chain observed AFTER base     → CHAIN_AHEAD  (origin advanced; fetch)
    local == base, chain root NEVER observed     → INDEX_STALE  (unplaceable — cannot say ahead or behind)
    local != base and chain != base              → DIVERGED     (both moved — reconcile, never fast-forward)
    roots differ, no ORDERABLE base              → LINEAGE_UNKNOWN
    no chain observation                         → NEVER_SEEN
    chain seen, no local tree observable         → NO_LOCAL_STATE

`LINEAGE_UNKNOWN`, `NO_LOCAL_STATE` and `INDEX_STALE` are not padding: each is a case where a 4-value enum
would have to lie, and every lie here points the operator at the wrong recovery action. `LINEAGE_UNKNOWN` is
the DELIBERATE degradation when kilai has no base to offer (e.g. a `kilai.json` written before the lineage
fields existed): an admitted unknown beats a guessed direction, because the two directions are opposite
instructions.

`INDEX_STALE` is the same admission, one step narrower: the BASE is orderable (we know where our own tree
sits), but the reported CHAIN root is one this worktree has never observed at all — not even as an earlier,
lagging entry. Nothing local can tell "a genuinely new root we haven't fetched yet" apart from "an old root
some replica of the index is stuck on, chronologically BEFORE our base, that we simply never happened to
fetch at that moment" — both look identical from here: a root absent from `observed_roots`, unequal to the
base. Guessing CHAIN_AHEAD for both is right for the first and silently wrong for the second, and it is
exactly the family of bug this module exists to close (see the R0..R3 lag-of-an-unobserved-root case in
`test_commit_tracking.py`). The recovery action is still "fetch" — that is the one operation that can turn
this admitted unknown into a real answer next time — so `needs_fetch` is still true for `INDEX_STALE`, but
the verdict itself does not claim a direction it cannot support.

COMPARABILITY IS NOT HEALTH. `Verdict.comparable` says "the record could compare two roots"; it is not a
green light — `DIVERGED` is perfectly comparable and needs a merge. `Verdict.needs_attention` is the health
predicate (anything that is not `IN_SYNC`), and it is what a CLI's exit code must follow.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterable, Mapping, Optional
from uuid import UUID, uuid5

# kilai's own lineage interface, imported from its DEPENDENCY-FREE module (`content.kilai` re-exports
# these names, but importing it here would pull `cryptography` in and break a keyless ops box, which is
# precisely where `ops/track-commits.py` runs).
from . import kilai_types as kilai
from .index_sync import IndexMisdirected, IndexReadClient, IndexUnreachable
from .keyring import atomic_write_text

# ---------------------------------------------------------------- layout

DEFAULT_BASE = "~/.mnem-archivist"
COMMITS_DIR = "commits"                  # top-level, beside `prompts/` — NOT under <substrate-address>
RECORD_FILENAME = "commit.yobj"
KILAI_STATE_FILENAME = kilai.WORKTREE_STATE_FILENAME   # kilai owns the name AND the shape

COMMIT_TRACKING_YTYPE = "/ytypes/commit_tracking/"
COMMIT_TRACKING_LABEL = "CommitTracking"
COMMIT_TRACKING_DESCRIPTION = "local commit-freshness cache."
RECORD_VERSION = 1
_UUID_NAMESPACE = UUID("6f1c9b40-2d7e-5a63-9c18-4b0e5d2a7f31")

DEFAULT_TIMEOUT = 5.0                    # per-request; a slow index must never hang the operator's shell

# Poll outcomes recorded on `chain.status` (the LAST attempt), separate from the last successful OBSERVATION.
STATUS_OK = "ok"
STATUS_UNKNOWN_BOOK = "unknown_book"     # the index answered and does not know this book (404 / empty)
STATUS_UNREACHABLE = "unreachable"       # no usable answer — MUST NOT disturb a previous observation
STATUS_SKIPPED = "skipped"               # the poll's time budget ran out before this book was asked
# (D7) THIS index answered 421 — "not mine, ask them" — for the book's channel. Distinct from
# STATUS_UNREACHABLE: an outage means no index answered usably; a 421 means ONE index gave a real,
# well-formed answer that says "wrong index," and the book may be perfectly healthy on the one it
# actually publishes to. Folding this into STATUS_UNREACHABLE would report an outage for a book that
# is not out — the confidently-wrong verdict this whole module exists to avoid.
STATUS_MISDIRECTED = "misdirected"


class Freshness:
    """Verdict vocabulary. Plain string constants (not an Enum) so the value round-trips through JSON and
    prints readably in a CLI without `.value` ceremony."""

    NEVER_SEEN = "never_seen"
    NO_LOCAL_STATE = "no_local_state"
    IN_SYNC = "in_sync"
    LOCAL_AHEAD = "local_ahead"
    CHAIN_AHEAD = "chain_ahead"
    DIVERGED = "diverged"
    LINEAGE_UNKNOWN = "lineage_unknown"
    # (D7) THIS index 421'd for the book — "not mine, ask them." Kept OUT of NEVER_SEEN/outage territory
    # on purpose: a 421 is a real, well-formed answer (the book may be healthy on the index it actually
    # publishes to), not evidence of an outage. See STATUS_MISDIRECTED and `compare()`.
    MISDIRECTED = "misdirected"
    INDEX_STALE = "index_stale"           # chain root never observed at all — direction unknowable locally

    ALL = (NEVER_SEEN, NO_LOCAL_STATE, IN_SYNC, LOCAL_AHEAD, CHAIN_AHEAD, DIVERGED, LINEAGE_UNKNOWN,
           MISDIRECTED, INDEX_STALE)


def _now_iso(now: Optional[str] = None) -> str:
    return now or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def commits_dir(*, base: "str | Path | None" = None) -> Path:
    return Path(base or DEFAULT_BASE).expanduser() / COMMITS_DIR


def _safe_archive_name(archive_name: str) -> str:
    """An archive label is a path segment here; refuse anything that could escape `commits/`. Archive
    labels in the wild are plain slugs (`mnembyte`, `acme-testnet`, `draft`) so this never bites."""
    name = str(archive_name or "").strip()
    if not name:
        raise ValueError("archive_name is required")
    if name in (".", "..") or "/" in name or "\\" in name or name.startswith("."):
        raise ValueError(f"archive_name {archive_name!r} must be a plain directory segment")
    return name


def record_path(archive_name: str, *, base: "str | Path | None" = None) -> Path:
    """`<base>/commits/<archive_name>/commit.yobj` — the one local freshness record for that archive."""
    return commits_dir(base=base) / _safe_archive_name(archive_name) / RECORD_FILENAME


def record_uuid(archive_name: str) -> str:
    """Deterministic per-archive uuid, so a re-created record after a loss carries the SAME uuid (it is the
    same record, rebuilt) instead of minting a new identity on every rebuild."""
    return str(uuid5(_UUID_NAMESPACE, f"commit-tracking:{_safe_archive_name(archive_name)}"))


# ---------------------------------------------------------------- the record (pure)

def empty_record(archive_name: str, *, index_url: Optional[str] = None) -> dict:
    """A fresh, book-less record. `index_url` is remembered as a CONVENIENCE for the next poll; it is not
    authority (the whoami / deployment record is), and a poll always takes the url it is given."""
    name = _safe_archive_name(archive_name)
    rec = {
        "ytype": COMMIT_TRACKING_YTYPE,
        "ytype_label": COMMIT_TRACKING_LABEL,
        "name": f"commit-tracking-{name}",
        "label": f"commit tracking ({name})",
        "description": COMMIT_TRACKING_DESCRIPTION,
        "uuid": record_uuid(name),
        "graph": [],
        "version": RECORD_VERSION,
        "archive": name,
        "cache": True,                   # self-describing: a reader knows it may delete this file freely
        "index_url": index_url,
        "updated_at": None,
        "books": {},
    }
    return rec


def load_record(archive_name: str, *, base: "str | Path | None" = None) -> dict:
    """The archive's record, or a fresh empty one when the file is missing/unreadable.

    A missing record is NOT an error and NOT "in sync" — every book then compares as `NEVER_SEEN`. A
    CORRUPT record is treated the same way (the cache is rebuildable, so refusing to start over a torn
    json would be strictly worse than re-polling)."""
    path = record_path(archive_name, base=base)
    try:
        raw = path.read_text(encoding="utf-8")
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
        return empty_record(archive_name)
    try:
        rec = json.loads(raw)
    except json.JSONDecodeError:
        return empty_record(archive_name)
    if not isinstance(rec, dict) or not isinstance(rec.get("books"), dict):
        return empty_record(archive_name)
    # The DIRECTORY is the archive's identity, never the file's own field: a record copied or restored into
    # another archive would otherwise keep pointing `save_record` at the archive it came from, so a poll of
    # `alpha` would write `commits/beta/commit.yobj` while alpha's own record stayed empty forever.
    rec["archive"] = _safe_archive_name(archive_name)
    return rec


def save_record(record: Mapping, *, base: "str | Path | None" = None) -> Path:
    """Write the record atomically (tmp + `os.replace`, `content.keyring.atomic_write_bytes`) so an
    interrupted poll can never leave a torn `commit.yobj` — the same guarantee the keyring and vault got
    in #402/#404. Keys are sorted so two polls that observed the same thing produce identical bytes."""
    path = record_path(record["archive"], base=base)
    atomic_write_text(str(path), json.dumps(dict(record), indent=2, sort_keys=True) + "\n", mode=0o600)
    return path


def _book_entry(record: dict, book_uuid: str) -> dict:
    books = record.setdefault("books", {})
    return books.setdefault(str(book_uuid), {})


def observe_chain(record: dict, book_uuid: str, root_kuri: Optional[str], *,
                  at: Optional[str] = None, index_url: Optional[str] = None,
                  status: str = STATUS_OK, error: Optional[str] = None) -> dict:
    """Record what the index just said about a book. Mutates and returns `record`.

    `seen_at` is when THIS root value was first observed and only moves when the value changes;
    `checked_at` is the last successful read; `attempted_at`/`status`/`error` describe the last attempt.
    That split is what makes a re-poll idempotent in the way that matters: an unchanged root does not
    rewrite the history of when it appeared.

    `root_kuri=None` with `status=STATUS_UNKNOWN_BOOK` is a real answer (the index does not know the book)
    and is recorded as such — but it still leaves any earlier observation in place, because "the index
    forgot" must not read as "the chain rewound"."""
    ts = _now_iso(at)
    entry = _book_entry(record, book_uuid)
    chain = entry.setdefault("chain", {})
    chain["attempted_at"] = ts
    chain["status"] = status
    chain["error"] = error
    if index_url:
        chain["index_url"] = index_url
    if status == STATUS_OK and root_kuri:
        if chain.get("root_kuri") != root_kuri:
            chain["root_kuri"] = root_kuri
            chain["seen_at"] = ts
        chain["checked_at"] = ts
    record["updated_at"] = ts
    return record


def note_unreachable(record: dict, book_uuid: str, *, error: str, at: Optional[str] = None,
                     index_url: Optional[str] = None) -> dict:
    """The index did not answer usably. Records the failed ATTEMPT and touches nothing else — the previous
    `root_kuri`/`seen_at`/`checked_at` survive verbatim, so an outage degrades the record's freshness but
    never its content (and never turns a known root into `NEVER_SEEN`)."""
    return observe_chain(record, book_uuid, None, at=at, index_url=index_url,
                         status=STATUS_UNREACHABLE, error=error)


def note_misdirected(record: dict, book_uuid: str, *, error: str, at: Optional[str] = None,
                     index_url: Optional[str] = None) -> dict:
    """(D7) THIS index answered — with a `421`, "not mine, ask them." Distinct from `note_unreachable`:
    the previous observation survives verbatim here too, but the ATTEMPT is recorded as `STATUS_MISDIRECTED`
    rather than `STATUS_UNREACHABLE`, so `compare()` can report `Freshness.MISDIRECTED` instead of a generic
    outage — a book that is healthy on a DIFFERENT index must never read as `NEVER_SEEN`/unreachable."""
    return observe_chain(record, book_uuid, None, at=at, index_url=index_url,
                         status=STATUS_MISDIRECTED, error=error)


def observe_local(record: dict, book_uuid: str, *, root_kuri: Optional[str],
                  base_root_kuri: Optional[str] = None, observed_roots: Iterable = (),
                  shallow: bool = False, pending_actions: int = 0,
                  at: Optional[str] = None, source: Optional[str] = None) -> dict:
    """Record the LOCAL tree's own state for a book.

    `root_kuri` is the working tree's OWN head, or None when there is no observable local tree (a shallow
    worktree — see `observe_local_lineage`). `base_root_kuri` is the LINEAGE base (the origin root the local
    tree descends from) and `observed_roots` is the ordered list of origin roots the worktree has seen; both
    come from `content.kilai`, and together they are what lets the comparison name WHO advanced. Everything
    here is derived from the tree on disk — re-derivable, never authoritative in this record."""
    ts = _now_iso(at)
    entry = _book_entry(record, book_uuid)
    local = entry.setdefault("local", {})
    local["root_kuri"] = root_kuri
    local["base_root_kuri"] = base_root_kuri
    local["observed_roots"] = [r for r in observed_roots]
    local["shallow"] = bool(shallow)
    local["pending_actions"] = int(pending_actions)
    local["observed_at"] = ts
    if source:
        local["source"] = source
    record["updated_at"] = ts
    return record


def observe_local_lineage(record: dict, lineage, *, at: Optional[str] = None,
                          source: Optional[str] = None) -> str:
    """Fold a `content.kilai.Lineage` into the record. Returns the book_uuid it recorded.

    This is the ONLY way local state enters the record: the facts come from kilai's own interface, so this
    module never re-derives lineage out of kilai's on-disk fields (which is how `known_root` — a CAS base —
    got mistaken for an ancestry base)."""
    observe_local(record, lineage.book_uuid, root_kuri=lineage.local_root_kuri,
                  base_root_kuri=lineage.base_root_kuri, observed_roots=lineage.observed_roots,
                  shallow=lineage.shallow, pending_actions=lineage.pending_actions,
                  at=at, source=source)
    return str(lineage.book_uuid)


def observe_local_from_kilai(record: dict, dep_dir: "str | Path", *, at: Optional[str] = None,
                             local_root_kuri: Optional[str] = None) -> Optional[str]:
    """Fold the kilai worktree at `dep_dir` into the record. Returns the book_uuid, or None when `dep_dir`
    holds no worktree. No Store, no chain, no network — `content.kilai.read_worktree_lineage` answers off
    the worktree's own persisted state.

    `local_root_kuri` is an optional override for a caller holding a LIVE `KilaiLocal` whose tree has moved
    since the state was written; it is ignored for a shallow worktree, which has no local root to state."""
    lineage = kilai.read_worktree_lineage(dep_dir)
    if lineage is None:
        return None
    if local_root_kuri and not lineage.shallow:
        lineage = replace(lineage, local_root_kuri=local_root_kuri)
    return observe_local_lineage(record, lineage, at=at, source=f"kilai:{dep_dir}")


def worktree_dirs(archive_name: str, *, base: "str | Path | None" = None) -> list:
    """Every kilai worktree belonging to an archive: the archive dir itself when it holds a `kilai.json`,
    plus any immediate child directory that does (the `ops/kilai.py --as <dir>` convention puts a worktree
    in its own dir, and an archive commonly hosts several — one per forked book)."""
    root = archive_dir(archive_name, base=base)
    if not root.is_dir():
        return []
    out = []
    if (root / KILAI_STATE_FILENAME).exists():
        out.append(root)
    for child in sorted(root.iterdir()):
        if child.is_dir() and (child / KILAI_STATE_FILENAME).exists():
            out.append(child)
    return out


def observe_local_worktrees(record: dict, archive_name: str, *, base: "str | Path | None" = None,
                            at: Optional[str] = None) -> list:
    """Refresh the LOCAL half of the record from every kilai worktree of this archive. Returns the book
    uuids observed. Pure disk reads — no network, so it is safe on the offline `status` path too.

    This is the shipped writer of `local.*`. Without it the record would only ever hold a chain half, and
    every verdict would collapse to `NEVER_SEEN`/`NO_LOCAL_STATE` — the whole "which is newer" question
    unanswerable, and a cron alarming forever."""
    seen = []
    for dep_dir in worktree_dirs(archive_name, base=base):
        book = observe_local_from_kilai(record, dep_dir, at=at)
        if book:
            seen.append(book)
    return seen


# ---------------------------------------------------------------- the comparison (pure, no network)

@dataclass(frozen=True)
class Verdict:
    """One book's freshness answer. `reason` is the operator-facing WHY (it distinguishes the two ways a
    book can be `NEVER_SEEN`: never polled at all, vs polled and unresolvable)."""

    book_uuid: str
    freshness: str
    reason: str
    local_root: Optional[str] = None
    chain_root: Optional[str] = None
    base_root: Optional[str] = None
    chain_seen_at: Optional[str] = None
    chain_checked_at: Optional[str] = None
    chain_status: Optional[str] = None
    local_observed_at: Optional[str] = None

    @property
    def needs_push(self) -> bool:
        """The local tree holds commits the chain does not — LOCAL_AHEAD or DIVERGED."""
        return self.freshness in (Freshness.LOCAL_AHEAD, Freshness.DIVERGED)

    @property
    def needs_fetch(self) -> bool:
        """The chain holds an advance the local tree does not — CHAIN_AHEAD or DIVERGED. `INDEX_STALE` is
        included too: it cannot claim a direction, but a fetch is still the one operation that can turn the
        admitted unknown into a real observation (it never hurts, and it is the only way out)."""
        return self.freshness in (Freshness.CHAIN_AHEAD, Freshness.DIVERGED, Freshness.INDEX_STALE)

    @property
    def comparable(self) -> bool:
        """COMPARABILITY, not health: True when the record actually had two roots to compare.

        This is NOT a green light and must never drive an exit code. `DIVERGED` is comparable and needs a
        merge; a transient index blip is incomparable and needs nothing but patience. Use
        :attr:`needs_attention` for "is anything wrong". (The predicate was previously named `answered` and
        was consumed as health — the two concepts are now separate on purpose.)"""
        return self.freshness in (Freshness.IN_SYNC, Freshness.LOCAL_AHEAD,
                                  Freshness.CHAIN_AHEAD, Freshness.DIVERGED)

    @property
    def needs_attention(self) -> bool:
        """HEALTH: True unless this book is known to be in sync. Everything else is either an action the
        operator owes the book (push / fetch / reconcile) or an ignorance the operator should resolve
        (never polled, no local tree, no orderable lineage). `IN_SYNC` is the only nothing-to-do state."""
        return self.freshness != Freshness.IN_SYNC

    def line(self) -> str:
        return f"{self.book_uuid}  {self.freshness:<16} {self.reason}"


def _root(value) -> Optional[str]:
    """A root kuri as a comparable value, or None when it is not one.

    Deliberately strict, because every loose spot here is a way for two non-roots to compare EQUAL and
    report `IN_SYNC`: `None`, `""` and whitespace-only are all "no root"; a non-`str` (a list, an int, a
    dict from a hand-edited or foreign-written record) is not a root at all and must not be compared to
    anything. Surrounding whitespace is NOT stripped — a root is a content address, so `" x"` and `"x"` are
    genuinely different strings and quietly equating them would invent an `IN_SYNC`."""
    return value if isinstance(value, str) and value.strip() else None


def compare(record: Mapping, book_uuid: str) -> Verdict:
    """Answer "local or chain — which is newer?" for ONE book, from the record alone. NO network call.

    A book absent from the record, or present with no successful chain observation, is `NEVER_SEEN` — the
    record does not know, and saying so is the point. It is never reported as `IN_SYNC`."""
    entry = ((record or {}).get("books") or {}).get(str(book_uuid))
    if not isinstance(entry, dict):
        return Verdict(str(book_uuid), Freshness.NEVER_SEEN,
                       "no record for this book — poll the index (or the book is unknown here)")
    # A PARTIALLY malformed entry (`{"chain": "oops"}` from a hand-edited or foreign-written record) must
    # DEGRADE to ignorance like a wholly corrupt record does — never raise, and never read as agreement.
    chain = entry.get("chain") if isinstance(entry.get("chain"), Mapping) else {}
    local = entry.get("local") if isinstance(entry.get("local"), Mapping) else {}
    chain_root = _root(chain.get("root_kuri"))
    local_root = _root(local.get("root_kuri"))
    base_root = _root(local.get("base_root_kuri"))
    observed = [r for r in (local.get("observed_roots") or ()) if _root(r)] \
        if isinstance(local.get("observed_roots"), (list, tuple)) else []
    common = {
        "local_root": local_root, "chain_root": chain_root, "base_root": base_root,
        "chain_seen_at": chain.get("seen_at"), "chain_checked_at": chain.get("checked_at"),
        "chain_status": chain.get("status"), "local_observed_at": local.get("observed_at"),
    }

    if not chain_root:
        status, attempted = chain.get("status"), chain.get("attempted_at")
        if not attempted:
            reason = "never polled — no index observation has been recorded"
        elif status == STATUS_MISDIRECTED:
            # (D7) a real, well-formed 421 — this index does not serve the book — is NOT the same claim as
            # an outage: the book may be perfectly healthy on the index it actually publishes to. Folding
            # it into NEVER_SEEN/"unreachable" would report an outage for a book that is not out.
            return Verdict(str(book_uuid), Freshness.MISDIRECTED,
                           f"this index does not serve this book (421 at {attempted}: "
                           f"{chain.get('error') or 'no detail'}) — ask the book's own index, not an "
                           "outage", **common)
        elif status == STATUS_UNREACHABLE:
            reason = f"index unreachable at {attempted} ({chain.get('error') or 'no detail'}) — never seen"
        elif status == STATUS_UNKNOWN_BOOK:
            reason = f"index does not know this book (checked {attempted}) — nothing anchored yet"
        elif status == STATUS_SKIPPED:
            reason = f"skipped at {attempted} (poll budget exhausted) — never seen"
        else:
            reason = f"no root observed (last attempt {attempted}, status {status})"
        return Verdict(str(book_uuid), Freshness.NEVER_SEEN, reason, **common)

    if not local_root:
        # No OBSERVABLE local tree. A shallow worktree lands here by design: it has no local tree, so its
        # only nameable root is ORIGIN's — recording that as "local" would compare the chain against itself
        # and report IN_SYNC over real unpushed work. Refusing the observation is the honest alternative.
        if local.get("shallow"):
            pending = int(local.get("pending_actions") or 0)
            detail = (f", and it is holding {pending} unpushed staged action(s): push to land them"
                      if pending else " (nothing staged); clone fully to compare roots")
            return Verdict(str(book_uuid), Freshness.NO_LOCAL_STATE,
                           "shallow worktree — it has no local tree of its own to compare" + detail,
                           **common)
        return Verdict(str(book_uuid), Freshness.NO_LOCAL_STATE,
                       "chain root known, but no local tree state recorded for this book", **common)

    if local_root == chain_root:
        return Verdict(str(book_uuid), Freshness.IN_SYNC,
                       f"local tree matches the root last seen at the index ({chain.get('checked_at')})",
                       **common)

    # The roots differ. Direction needs an ORDERABLE lineage base — see the module docstring. A base we
    # cannot place in the observed sequence cannot distinguish "origin advanced" from "the index lags", and
    # a guessed direction is worse than an admitted unknown: the two point at opposite recovery actions.
    if not base_root or base_root not in observed:
        return Verdict(str(book_uuid), Freshness.LINEAGE_UNKNOWN,
                       "local and chain roots differ, and kilai supplied no lineage base that can be "
                       "placed in the worktree's observed origin roots — cannot say which is newer; "
                       "run `kilai fetch` to establish a base", **common)

    base_at = observed.index(base_root)
    if chain_root in observed and observed.index(chain_root) < base_at:
        # The index is reporting a root this worktree observed BEFORE the one its tree sits on — a LAGGING
        # index, not an advance. This is the post-push state, where reading `chain != base` as "the other
        # side moved" would tell the operator to fetch when their work is already anchored.
        return Verdict(str(book_uuid), Freshness.LOCAL_AHEAD,
                       "the index still reports a root older than the local tree's base — our work is "
                       "anchored and the index lags; nothing to do but let the projection catch up",
                       **common)
    if chain_root == base_root:
        return Verdict(str(book_uuid), Freshness.LOCAL_AHEAD,
                       "local tree advanced past the root the index still reports — the draft is newer",
                       **common)
    if local_root == base_root:
        # Our tree has not moved off its base, so we hold nothing unpushed. If the chain root has been
        # OBSERVED by this worktree (a prior fetch appended it, per `note_observed_root`), it is provably
        # after `base_at` — the lag branch above already ruled out "before" — so CHAIN_AHEAD is a fact, not
        # a guess.
        if chain_root in observed:
            return Verdict(str(book_uuid), Freshness.CHAIN_AHEAD,
                           "the index reports a root past the local base — the chain is newer; fetch",
                           **common)
        # The chain root has NEVER been observed by this worktree. When `observed` holds nothing but the
        # base itself (the ordinary "cloned, never fetched since" state — this worktree's ENTIRE observed
        # history is its own base), any differing root can only be a forward advance from this worktree's
        # point of view, and CHAIN_AHEAD is the module's own established, tested default for exactly that
        # state (`test_chain_ahead_when_the_local_tree_still_sits_on_the_base`).
        #
        # But once `observed` holds more than just the base — real fetch/push history exists, meaning
        # origin's timeline has at least one KNOWN point besides where we now sit — an unobserved root is
        # genuinely unplaceable: it is indistinguishable from a root that predates one of those known
        # points, which some replica of the index could be stuck reporting (the R0/R1/R2/R3 case: observed
        # history skips an intermediate origin advance — see the module docstring and
        # `test_an_unobserved_lag_root_is_not_reported_chain_ahead`). Guessing CHAIN_AHEAD there is a
        # confident direction the data does not support, so it degrades to INDEX_STALE — still pointed at
        # "fetch" (`needs_fetch` stays True; that is the one act that can resolve the unknown), but honest
        # that the direction itself is not established.
        if len(observed) <= 1:
            return Verdict(str(book_uuid), Freshness.CHAIN_AHEAD,
                           "the index reports a root past the local base — the chain is newer; fetch",
                           **common)
        return Verdict(str(book_uuid), Freshness.INDEX_STALE,
                       "the index reports a root this worktree has never observed, and this worktree's "
                       "history holds other observations besides its own base — it cannot be placed "
                       "before or after the local base, so this may be a genuine advance or a "
                       "stale/lagging index projection; fetch to establish an observation", **common)
    return Verdict(str(book_uuid), Freshness.DIVERGED,
                   "local and chain both advanced past the shared base — reconcile (kilai merge), "
                   "never a fast-forward", **common)


def compare_all(record: Mapping) -> list:
    """Every book in the record, compared, ordered by book uuid (stable output for a CLI/diff)."""
    return [compare(record, b) for b in sorted((record or {}).get("books") or {})]


def current_record(archive_name: str, *, base: "str | Path | None" = None,
                   local: bool = True, at: Optional[str] = None) -> dict:
    """The archive's record with its LOCAL half refreshed from the worktrees on disk (not persisted).

    Reading a worktree's state costs no network, and a draft moves between polls — so the freshness answer
    should reflect the tree as it is NOW, not as the last `poll` saw it. `local=False` gives the raw
    as-stored view."""
    record = load_record(archive_name, base=base)
    if local:
        observe_local_worktrees(record, record["archive"], base=base, at=at)
    return record


def freshness_of(archive_name: str, book_uuid: str, *, base: "str | Path | None" = None,
                 local: bool = True) -> Verdict:
    """The whole point, in one call: load the local record and answer. Local file reads only, no network."""
    return compare(current_record(archive_name, base=base, local=local), book_uuid)


# ---------------------------------------------------------------- discovery (what to poll)

def discover_books(source: Mapping) -> tuple:
    """`(index_url, {book_uuid: role})` from a `deployment.json` or a `whoami` yObj — the two records that
    already name an operator's books and their index.

    This is where the loss-tolerance property is cashed in: the poller needs an index URL and a book list,
    and BOTH come from outside `commits/` (ultimately from the operator's address + one index URL, via the
    principal book's whoami). The index has no listing API (`/books` 404s), so the list must be brought;
    the record itself is never consulted to decide what to poll."""
    src = source or {}
    custodian = src.get("custodian") or {}
    deployment = src.get("deployment") or {}
    index_url = (src.get("index") or src.get("index_url") or custodian.get("index_url")
                 or deployment.get("content_index"))
    books: dict = {}
    pbook = src.get("principal_book")
    if isinstance(pbook, Mapping) and pbook.get("uuid"):
        books[str(pbook["uuid"])] = "principal_book"
    elif isinstance(pbook, str) and pbook:
        books[pbook] = "principal_book"
    for key, role in (("request_book", "custodian_request_book"),
                      ("principal_book", "custodian_principal_book")):
        val = custodian.get(key)
        if isinstance(val, str) and val:
            books.setdefault(val, role)
    for extra in (src.get("books") or ()):
        if isinstance(extra, Mapping) and extra.get("uuid"):
            books.setdefault(str(extra["uuid"]), str(extra.get("role") or "book"))
        elif isinstance(extra, str) and extra:
            books.setdefault(extra, "book")
    return index_url, books


# ---------------------------------------------------------------- the poller

@dataclass
class PollReport:
    """What one poll did — the operator's "once in a while" run, summarised."""

    archive: str
    index_url: Optional[str] = None
    asked: list = field(default_factory=list)          # books an index request was made for
    advanced: list = field(default_factory=list)       # books whose observed root CHANGED
    unchanged: list = field(default_factory=list)      # asked, answered, same root as before
    unknown: list = field(default_factory=list)        # index answered: does not know this book
    unreachable: list = field(default_factory=list)    # [(book_uuid, error)] — prior observation preserved
    # (D7) [(book_uuid, error)] — THIS index 421'd (not mine, ask them); prior observation preserved, same
    # as `unreachable`, but kept as its own list: a caller must be able to tell "outage" from "wrong index"
    # (`ok` folds both in, since NEITHER is a usable answer for THIS index — but the two are not the same
    # incident and `compare()` reports them as different verdicts).
    misdirected: list = field(default_factory=list)
    skipped: list = field(default_factory=list)        # budget ran out before asking
    local: list = field(default_factory=list)          # books whose LOCAL half was refreshed from a worktree
    record_path: Optional[str] = None

    @property
    def ok(self) -> bool:
        """True when every requested book got a usable answer from THIS index (no outage, no misdirect,
        nothing skipped)."""
        return not self.unreachable and not self.misdirected and not self.skipped


def poll_archive(archive_name: str, *, index_url: str, book_uuids: Iterable[str],
                 base: "str | Path | None" = None, timeout: float = DEFAULT_TIMEOUT,
                 budget: Optional[float] = None, fetch_root: Optional[Callable[[str], Optional[str]]] = None,
                 at: Optional[str] = None, clock: Optional[Callable[[], float]] = None,
                 save: bool = True, local: bool = True) -> PollReport:
    """Refresh the archive's record from the index. Safe to run repeatedly; never raises on a bad index.

    Refreshes BOTH halves: the chain half from the index, and the local half from every kilai worktree of
    this archive (`observe_local_worktrees` — disk only, no network). Without the local half every verdict
    would collapse to `NEVER_SEEN`/`NO_LOCAL_STATE` and the question this module exists to answer would be
    unanswerable. Set `local=False` to poll the chain half alone.

    Idempotence: polling twice with an unchanged root leaves `root_kuri`/`seen_at` exactly as they were
    (only `checked_at`/`attempted_at` move), so a cron-ish "once in a while" loop converges instead of
    churning.

    Never blocks: each request carries `timeout` (default 5s), and an optional whole-run `budget` (seconds)
    stops issuing requests once it is exhausted — the remaining books are recorded `skipped`, which reads
    as `NEVER_SEEN`, not as agreement.

    Tolerates an unreachable index: a failure records the attempt and PRESERVES the previous observation
    (`note_unreachable`). The record is written once, atomically, at the end — a crash mid-poll leaves the
    previous record intact, and re-running simply re-polls.

    `fetch_root(book_uuid) -> root|None` is injected in tests (raise `IndexUnreachable` to simulate an
    outage); production builds one `IndexReadClient` — the shared index read face, not a private client."""
    record = load_record(archive_name, base=base)
    record["index_url"] = index_url
    report = PollReport(archive=record["archive"], index_url=index_url)
    if fetch_root is None:
        fetch_root = IndexReadClient(index_url, timeout=timeout).root_kuri
    tick = clock or time.monotonic
    started = tick()

    for book_uuid in book_uuids:
        book_uuid = str(book_uuid)
        if budget is not None and (tick() - started) >= budget:
            observe_chain(record, book_uuid, None, at=at, index_url=index_url, status=STATUS_SKIPPED,
                          error=f"poll budget of {budget}s exhausted")
            report.skipped.append(book_uuid)
            continue
        report.asked.append(book_uuid)
        before = (((record.get("books") or {}).get(book_uuid) or {}).get("chain") or {}).get("root_kuri")
        try:
            root = fetch_root(book_uuid)
        except IndexMisdirected as e:      # (D7) checked BEFORE IndexUnreachable — it is a subclass
            note_misdirected(record, book_uuid, error=str(e), at=at, index_url=index_url)
            report.misdirected.append((book_uuid, str(e)))
            continue
        except IndexUnreachable as e:
            note_unreachable(record, book_uuid, error=str(e), at=at, index_url=index_url)
            report.unreachable.append((book_uuid, str(e)))
            continue
        except Exception as e:  # noqa: BLE001 — an injected fetcher may raise anything; never lose the run
            note_unreachable(record, book_uuid, error=f"{type(e).__name__}: {e}", at=at, index_url=index_url)
            report.unreachable.append((book_uuid, f"{type(e).__name__}: {e}"))
            continue
        if root:
            observe_chain(record, book_uuid, root, at=at, index_url=index_url, status=STATUS_OK)
            (report.advanced if root != before else report.unchanged).append(book_uuid)
        else:
            observe_chain(record, book_uuid, None, at=at, index_url=index_url,
                          status=STATUS_UNKNOWN_BOOK)
            report.unknown.append(book_uuid)

    if local:
        # The LOCAL half, from the archive's kilai worktrees. Deliberately AFTER the chain loop and in the
        # same single atomic write — one poll leaves the record with both halves or neither.
        report.local = observe_local_worktrees(record, record["archive"], base=base, at=at)
    if save:
        report.record_path = str(save_record(record, base=base))
    return report


def poll_from_deployment(archive_name: str, *, deployment: Mapping,
                         base: "str | Path | None" = None, **kw) -> PollReport:
    """`poll_archive` with the index URL + book list taken from a `deployment.json` / whoami
    (`discover_books`) — the re-discovery path a lost `commits/` tree is rebuilt through."""
    index_url, books = discover_books(deployment)
    if not index_url:
        raise ValueError("no index url in the deployment/whoami record — cannot poll")
    return poll_archive(archive_name, index_url=index_url, book_uuids=list(books), base=base, **kw)


def archive_dirs(*, base: "str | Path | None" = None) -> list:
    """Archive labels that look like local archives under `<base>` (a dir that is not `commits`/`prompts`
    and holds a `deployment.json` or a `kilai.json`). Convenience for a CLI's "all archives" run."""
    root = Path(base or DEFAULT_BASE).expanduser()
    out = []
    for child in sorted(root.iterdir()) if root.is_dir() else ():
        if not child.is_dir() or child.name in (COMMITS_DIR, "prompts") or child.name.startswith("."):
            continue
        if (child / "deployment.json").exists() or (child / KILAI_STATE_FILENAME).exists():
            out.append(child.name)
    return out


def archive_dir(archive_name: str, *, base: "str | Path | None" = None) -> Path:
    return Path(base or DEFAULT_BASE).expanduser() / _safe_archive_name(archive_name)


def load_deployment(archive_name: str, *, base: "str | Path | None" = None) -> Optional[dict]:
    """`<base>/<archive>/deployment.json` — the local pointer cache whose truth is the whoami leaf."""
    path = archive_dir(archive_name, base=base) / "deployment.json"
    try:
        dep = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError, PermissionError, json.JSONDecodeError):
        return None
    return dep if isinstance(dep, dict) else None


__all__ = [
    "COMMITS_DIR", "COMMIT_TRACKING_YTYPE", "DEFAULT_BASE", "DEFAULT_TIMEOUT", "RECORD_FILENAME",
    "STATUS_OK", "STATUS_SKIPPED", "STATUS_UNKNOWN_BOOK", "STATUS_UNREACHABLE", "STATUS_MISDIRECTED",
    "Freshness", "PollReport", "Verdict",
    "archive_dir", "archive_dirs", "commits_dir", "compare", "compare_all", "current_record",
    "discover_books", "empty_record", "freshness_of", "load_deployment", "load_record",
    "note_misdirected", "note_unreachable", "observe_chain", "observe_local", "observe_local_from_kilai",
    "observe_local_lineage", "observe_local_worktrees", "poll_archive", "poll_from_deployment",
    "record_path", "record_uuid", "save_record", "worktree_dirs",
]
