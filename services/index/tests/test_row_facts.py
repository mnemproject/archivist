"""IX1b — the index projects each row's levels, type ancestry, and the commits that created and last
changed it (docs/oar-store-lane-and-timeline-plan.md, IX1b).

Real trees (`content.cascade` with IX1a entry facts), a real commit chain (`content.commit.build_commit`,
stored beside the tree), the real refresh (`content.index_refresh.refresh_tree`) and all three backends —
memory, sqlite, and Datastore over its fake — so parity is a property of the shared rule
(`index.repository.row_facts`), not of three hand-kept copies.
"""
from __future__ import annotations

import sqlite3
import time

import pytest

from content.cascade import Leaf, cascade
from content.commit import build_commit
from content.index_refresh import landed_steps, refresh_tree
from content.store import ContentStore, LocalDirBackend
from content.tree import LIST_YTYPE, canonical_json

from index.backfill import BackfillRefused, backfill_row_facts
from index.datastore_repository import _BOOK_KIND, _PATH_KIND, DatastoreRepository, InMemoryDatastore
from index.repository import InMemoryRepository, SqliteRepository, path_levels

BOOK = "11111111-2222-3333-4444-555555555555"
NOTE = "/.ytypes/journal_entry/"
BASE_NOTE = "/.ytypes/note/"
BASE = "/ytypes/base/"
RAW = "/ytypes/file/"


# ---- a book with a commit chain ---------------------------------------------------------------------------

class Chain:
    """A book built through commits: each `commit(files)` cascades the whole `{path: (bytes, ytypes|None)}`
    state (IX1a entry facts on the typed leaves), stores the commit yObj beside it, and returns
    `(root, commit_kuri)`."""

    def __init__(self, store):
        self.store, self.head, self.root, self.seq, self.files = store, None, None, 0, {}
        self.commits: list = []

    def commit(self, files: dict, at: str = None, *, missing=(), elsewhere=None) -> tuple:
        """`missing` paths have their leaf bytes put in `elsewhere`, not the book's store — a partially
        stranded upload (the folders landed, the leaf bytes did not)."""
        leaves = []
        for p, (data, chain) in sorted(files.items()):
            yt = chain[0] if chain else RAW
            holder = elsewhere if p in missing else self.store
            leaves.append(Leaf(path=p, kuri=holder.put(data), ytype=yt, size=len(data), ytypes=chain))
        root = cascade(leaves, self.store).root_kuri
        docs = []
        old = {p: d for p, (d, _c) in self.files.items()}
        for p, (d, _c) in files.items():
            if p not in old:
                docs.append({"path": p, "kuri": "blake3://x", "change": "added"})
            elif old[p] != d:
                docs.append({"path": p, "kuri": "blake3://x", "change": "modified"})
        docs += [{"path": p, "change": "removed"} for p in old if p not in files]
        c = build_commit(seq=self.seq, from_root=self.root, to_root=root, previous_commit_kuri=self.head,
                         documents=docs, changed=[], committed_at=at or f"2026-09-{10 + self.seq:02d}T00:00:00Z",
                         book=BOOK)
        kuri = self.store.put(canonical_json(c).encode("utf-8"))
        self.head, self.root, self.files = kuri, root, dict(files)
        self.seq += 1
        self.commits.append((kuri, c))
        return root, kuri

    def at(self, i: int) -> str:
        return self.commits[i][1]["committed_at"]


@pytest.fixture()
def store(tmp_path):
    return ContentStore(LocalDirBackend(tmp_path / "store"))


def _memory(_tmp):
    return InMemoryRepository()


def _sqlite(tmp):
    tmp.mkdir(parents=True, exist_ok=True)
    return SqliteRepository(str(tmp / "index.db"))


def _datastore(_tmp):
    return DatastoreRepository(InMemoryDatastore())


BACKENDS = [_memory, _sqlite, _datastore]


@pytest.fixture(params=BACKENDS, ids=["memory", "sqlite", "datastore"])
def repo(request, tmp_path):
    return request.param(tmp_path)


def _history(chain: Chain) -> list:
    """A four-commit history exercising add, re-file, untouched, remove and a deep typed record."""
    s1 = {"/journal/vig/2026-09/10/a.yobj": (b"a1", (NOTE, BASE_NOTE, BASE)),
          "/journal/vig/2026-09/10/b.yobj": (b"b1", (NOTE, BASE_NOTE, BASE)),
          "/uploads/raw.bin": (b"raw", None)}
    s2 = {**s1, "/journal/vig/2026-09/10/a.yobj": (b"a2", (NOTE, BASE_NOTE, BASE)),   # re-filed
          "/urls/vig/c.yobj": (b"c1", (BASE_NOTE, BASE))}                          # added
    s3 = {k: v for k, v in s2.items() if k != "/journal/vig/2026-09/10/b.yobj"}      # removed
    s4 = {**s3, "/top.txt": (b"t", None)}                                         # shallow add
    return [chain.commit(s) for s in (s1, s2, s3, s4)]


def _live(store, repo, chain_steps):
    for root, kuri in chain_steps:
        refresh_tree(store, repo, BOOK, root, commit=kuri)
    return repo.book_facts(BOOK)


# ---- levels -----------------------------------------------------------------------------------------------

def test_levels_are_the_first_three_segments():
    assert path_levels("/") == {"level1": "", "level2": "", "level3": ""}
    assert path_levels("/journal") == {"level1": "journal", "level2": "", "level3": ""}
    assert path_levels("journal/vig/2026-09/28/x.yobj") == {
        "level1": "journal", "level2": "vig", "level3": "2026-09"}


def test_rows_carry_levels_for_deep_and_shallow_paths(store, repo):
    chain = Chain(store)
    _live(store, repo, _history(chain))
    deep = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert (deep["level1"], deep["level2"], deep["level3"]) == ("journal", "vig", "2026-09")
    shallow = repo.path_facts(BOOK, "/top.txt")
    assert (shallow["level1"], shallow["level2"], shallow["level3"]) == ("top.txt", None, None)
    root = repo.path_facts(BOOK, "/")
    assert (root["level1"], root["level2"], root["level3"]) == (None, None, None)


# ---- stamps -----------------------------------------------------------------------------------------------

def test_a_delta_refresh_stamps_exactly_the_changed_paths(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    (_r1, c1), (_r2, c2), (_r3, c3), (_r4, c4) = steps
    refresh_tree(store, repo, BOOK, steps[0][0], commit=c1)
    refresh_tree(store, repo, BOOK, steps[1][0], commit=c2)
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    b = repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj")
    c = repo.path_facts(BOOK, "/urls/vig/c.yobj")
    raw = repo.path_facts(BOOK, "/uploads/raw.bin")
    # re-filed: keeps created, moves changed
    assert (a["created_commit"], a["created_at"], a["changed_commit"], a["changed_at"]) == (
        c1, chain.at(0), c2, chain.at(1))
    # untouched: keeps both
    assert (b["created_commit"], b["changed_commit"]) == (c1, c1)
    assert (raw["created_commit"], raw["changed_commit"]) == (c1, c1)
    # added: both from the commit that added it
    assert (c["created_commit"], c["changed_commit"], c["created_at"]) == (c2, c2, chain.at(1))
    # folders ride the same rule: the root changed in c2, the untouched /uploads did not
    assert (repo.path_facts(BOOK, "/")["created_commit"], repo.path_facts(BOOK, "/")["changed_commit"]) == (c1, c2)
    assert repo.path_facts(BOOK, "/uploads")["changed_commit"] == c1
    refresh_tree(store, repo, BOOK, steps[2][0], commit=c3)
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj") is None        # a removed path leaves
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")["changed_commit"] == c2   # untouched in c3


def test_a_refresh_without_a_commit_keeps_created_and_leaves_changed_unknown(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    refresh_tree(store, repo, BOOK, steps[0][0], commit=steps[0][1])
    refresh_tree(store, repo, BOOK, steps[1][0])                       # no commit known
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert a["created_commit"] == steps[0][1] and a["changed_commit"] is None and a["changed_at"] is None
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj")["changed_commit"] == steps[0][1]


def test_a_head_AHEAD_of_the_root_walks_back_to_the_commit_that_landed_it(store, repo):
    """Both lanes read the head AFTER the root, so a commit landing in between hands the refresh a head
    newer than `to_root`. Stamping nothing there left those rows unstamped for good (the next refresh
    starts from `to_root`) — the gate's finding 3. The walk passes over the newer commits instead."""
    chain = Chain(store)
    steps = _history(chain)
    refresh_tree(store, repo, BOOK, steps[0][0], commit=steps[0][1])
    refresh_tree(store, repo, BOOK, steps[1][0], commit=steps[3][1])   # head c4, root r2
    c = repo.path_facts(BOOK, "/urls/vig/c.yobj")
    assert (c["created_commit"], c["created_at"]) == (steps[1][1], chain.at(1))
    refresh_tree(store, repo, BOOK, steps[3][0], commit=steps[3][1])   # the next event
    top = repo.path_facts(BOOK, "/top.txt")
    assert (top["created_commit"], top["created_at"]) == (steps[3][1], chain.at(3))
    assert repo.book_facts(BOOK) == _live(store, InMemoryRepository(), steps)


def test_a_head_that_never_landed_the_root_stamps_nothing(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    refresh_tree(store, repo, BOOK, steps[0][0], commit=steps[0][1])
    refresh_tree(store, repo, BOOK, steps[1][0], commit=steps[0][1])   # a head BEHIND the root
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["created_commit"] is None


def test_a_coalesced_refresh_replays_one_delta_per_commit(store, tmp_path):
    for make in BACKENDS:
        s = ContentStore(LocalDirBackend(tmp_path / f"s-{make.__name__}"))
        chain = Chain(s)
        steps = _history(chain)
        live = _live(s, make(tmp_path / f"a-{make.__name__}"), steps)
        coalesced = make(tmp_path / f"b-{make.__name__}")
        refresh_tree(s, coalesced, BOOK, steps[0][0], commit=steps[0][1])
        stats: dict = {}
        refresh_tree(s, coalesced, BOOK, steps[3][0], commit=steps[3][1], stats=stats)   # c2..c4 at once
        assert stats["steps"] == 3
        assert coalesced.book_facts(BOOK) == live


def test_landed_steps_walk_back_to_the_base_and_fall_back_honestly(store):
    chain = Chain(store)
    (r1, c1), (r2, c2), (r3, c3), (r4, c4) = _history(chain)
    assert [(f, t, s["kuri"]) for f, t, s in landed_steps(store, r1, r4, c4)] == [
        (r1, r2, c2), (r2, r3, c3), (r3, r4, c4)]
    # the base is past the limit → one step stamped with the head (an upper bound)
    assert [(f, t, s["kuri"]) for f, t, s in landed_steps(store, r1, r4, c4, limit=2)] == [(r1, r4, c4)]
    # a cold base never replays from genesis
    assert [(f, t, s["kuri"]) for f, t, s in landed_steps(store, None, r4, c4)] == [(None, r4, c4)]
    # a head AHEAD of to_root: the walk passes over c4 to the commit that landed r3
    assert [(f, t, s["kuri"]) for f, t, s in landed_steps(store, r1, r3, c4)] == [(r1, r2, c2), (r2, r3, c3)]
    # the pass-over that LOCATES to_root does NOT spend the replay budget: c4 is skipped for free, so with
    # `limit=2` the effective head c3 still replays back through c2 to the base (two replay steps fit). The
    # replay bound only collapses when the BASE is further back than `limit` real commits from to_root's
    # commit — never merely because the head ran ahead (the OAR-timeline gap: that used to strand every row
    # unstamped once the head led to_root by more than `limit`).
    assert [(f, t, s["kuri"]) for f, t, s in landed_steps(store, r1, r3, c4, limit=2)] == [
        (r1, r2, c2), (r2, r3, c3)]
    # no commit on the walk landed to_root (the head is behind it), or none given → unknown
    assert landed_steps(store, r2, r3, c1) == [(r2, r3, None)]
    assert landed_steps(store, r1, r3, None) == [(r1, r3, None)]


# ---- ancestry ---------------------------------------------------------------------------------------------

def test_ytypes_come_from_the_entries_with_the_fallback_for_entries_without(store, repo):
    chain = Chain(store)
    _live(store, repo, _history(chain))
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")["ytypes"] == [NOTE, BASE_NOTE, BASE]
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["ytypes"] == [BASE_NOTE, BASE]
    assert repo.path_facts(BOOK, "/uploads/raw.bin")["ytypes"] == [RAW]           # no entry facts → [ytype]
    assert repo.path_facts(BOOK, "/journal")["ytypes"] == [LIST_YTYPE]            # a folder is its list type


def test_an_ancestor_type_filter_matches_descendants(store, tmp_path):
    """The query IX2 builds on is expressible on both real backends: Datastore list-property equality, and
    sqlite's `path_ytypes` side table."""
    chain = Chain(store)
    steps = _history(chain)
    client = InMemoryDatastore()
    ds = DatastoreRepository(client)
    _live(store, ds, steps)
    hits = {e["path"] for e in client.query(_PATH_KIND, equals={"ytypes": BASE_NOTE}, ancestor=(_BOOK_KIND, BOOK))}
    assert hits == {"/journal/vig/2026-09/10/a.yobj", "/urls/vig/c.yobj"}
    exact = {e["path"] for e in client.query(_PATH_KIND, equals={"ytypes": NOTE, "level1": "journal"},
                                              ancestor=(_BOOK_KIND, BOOK))}
    assert exact == {"/journal/vig/2026-09/10/a.yobj"}
    sq = SqliteRepository(str(tmp_path / "q.db"))
    _live(store, sq, steps)
    rows = sq._conn.execute("SELECT path FROM path_ytypes WHERE book_uuid = ? AND ytype = ? ORDER BY path",
                            (BOOK, BASE_NOTE)).fetchall()
    assert [r[0] for r in rows] == ["/journal/vig/2026-09/10/a.yobj", "/urls/vig/c.yobj"]


def test_an_unchanged_record_keeps_its_ancestry_when_a_writer_states_none(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    _live(store, repo, steps[:1])
    # a paths+ytype writer (the pushed projection) re-states the same kuris without ancestry
    from content.index_refresh import full_projection_entries
    paths, ytypes, sizes = full_projection_entries(store, steps[0][0])
    repo.put_book(BOOK, root_kuri=steps[0][0], paths=paths, ytypes=ytypes, sizes=sizes)
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert a["ytypes"] == [NOTE, BASE_NOTE, BASE] and a["created_commit"] == steps[0][1]


# ---- parity -----------------------------------------------------------------------------------------------

def test_parity_across_the_three_backends(store, tmp_path):
    chain = Chain(store)
    steps = _history(chain)
    got = [_live(store, make(tmp_path / f"p-{i}"), steps) for i, make in enumerate(BACKENDS)]
    assert got[0] == got[1] == got[2]
    assert len(got[0]) > 8


def test_wholesale_equals_delta_for_the_same_end_state(store, tmp_path):
    for i, make in enumerate(BACKENDS):
        chain = Chain(ContentStore(LocalDirBackend(tmp_path / f"w{i}")))
        steps = _history(chain)
        delta = _live(chain.store, make(tmp_path / f"d{i}"), steps)
        whole = make(tmp_path / f"h{i}")
        for root, kuri in steps:                                   # every step a WHOLESALE rebuild
            stats: dict = {}
            refresh_tree(chain.store, whole, BOOK, root, from_root=None, commit=kuri, stats=stats)
            assert stats["path"] == "wholesale"
        assert whole.book_facts(BOOK) == delta, make.__name__


# ---- the backfill -----------------------------------------------------------------------------------------

def _pre_ix1b(store, repo, root):
    """The index as it stood before IX1b: the final state projected paths + ytype + size only."""
    from content.index_refresh import full_projection_entries
    paths, ytypes, sizes = full_projection_entries(store, root)
    repo.put_book(BOOK, root_kuri=root, paths=paths, ytypes=ytypes, sizes=sizes)


def test_backfill_equals_replay(store, tmp_path):
    for i, make in enumerate(BACKENDS):
        chain = Chain(ContentStore(LocalDirBackend(tmp_path / f"b{i}")))
        steps = _history(chain)
        live = _live(chain.store, make(tmp_path / f"l{i}"), steps)
        target = make(tmp_path / f"t{i}")
        _pre_ix1b(chain.store, target, steps[-1][0])
        dry = backfill_row_facts(chain.store, target, BOOK, chain.head)
        assert dry["rows_written"] == 0 and dry["rows_differing"] > 0 and dry["stamped_before"] == 0
        assert target.book_facts(BOOK) != live                     # a dry run wrote nothing
        out = backfill_row_facts(chain.store, target, BOOK, chain.head, dry_run=False)
        assert out["rows_written"] == out["rows_differing"] > 0
        assert out["stamped_after"] == out["rows"] and out["commits_replayed"] == 4
        assert target.book_facts(BOOK) == live, make.__name__
        again = backfill_row_facts(chain.store, target, BOOK, chain.head, dry_run=False)
        assert again["rows_written"] == 0                          # idempotent
        assert target.root_kuri(BOOK) == steps[-1][0]              # never moves the root


def test_backfill_restates_the_root_the_index_holds_not_a_newer_head(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    _pre_ix1b(store, repo, steps[1][0])                            # the index is two commits behind
    backfill_row_facts(store, repo, BOOK, chain.head, dry_run=False)
    assert repo.root_kuri(BOOK) == steps[1][0]
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj")["changed_commit"] == steps[0][1]
    assert repo.path_facts(BOOK, "/top.txt") is None


def test_backfill_leaves_a_row_that_moved_since(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    _pre_ix1b(store, repo, steps[-1][0])
    repo.refresh_paths(BOOK, root_kuri=steps[-1][0], upserts={"/top.txt": "blake3://" + "ab" * 32},
                       removals=[])
    out = backfill_row_facts(store, repo, BOOK, chain.head, dry_run=False)
    assert "/top.txt" in out["unmatched"]
    assert repo.path_facts(BOOK, "/top.txt")["created_commit"] is None


def test_backfill_refuses_a_root_that_is_not_on_the_chain(store, repo):
    chain = Chain(store)
    _history(chain)
    repo.put_book(BOOK, root_kuri="blake3://" + "cd" * 32, paths={"/": "blake3://" + "cd" * 32})
    with pytest.raises(BackfillRefused):
        backfill_row_facts(store, repo, BOOK, chain.head)
    with pytest.raises(BackfillRefused):
        backfill_row_facts(store, InMemoryRepository(), BOOK, chain.head)   # nothing projected


# ---- migration, root-last, wrappers ------------------------------------------------------------------------

def test_an_old_sqlite_index_migrates_and_its_rows_read_as_unknown(store, tmp_path):
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE books (book_uuid TEXT PRIMARY KEY, root_kuri TEXT NOT NULL);
        CREATE TABLE paths (book_uuid TEXT NOT NULL, path TEXT NOT NULL, kuri TEXT NOT NULL,
                            PRIMARY KEY (book_uuid, path));
    """)
    chain = Chain(store)
    steps = _history(chain)
    conn.execute("INSERT INTO books VALUES (?, ?)", (BOOK, steps[0][0]))
    from content.index_refresh import full_projection
    conn.executemany("INSERT INTO paths VALUES (?, ?, ?)",
                     [(BOOK, p, k) for p, k in full_projection(store, steps[0][0]).items()])
    conn.commit()
    conn.close()
    repo = SqliteRepository(db)
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert a["ytypes"] == [] and a["created_commit"] is None and a["level1"] is None
    refresh_tree(store, repo, BOOK, steps[1][0], commit=steps[1][1])
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert a["created_commit"] is None and a["changed_commit"] == steps[1][1]    # created unknown, kept so
    assert a["level1"] == "journal"
    out = backfill_row_facts(store, repo, BOOK, chain.commits[1][0], dry_run=False)
    assert out["rows_written"] > 0
    assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")["created_commit"] == steps[0][1]


class _Recording(InMemoryDatastore):
    def __init__(self):
        super().__init__()
        self.log: list = []

    def upsert(self, kind, name, props, **kw):
        self.log.append(kind)
        super().upsert(kind, name, props, **kw)


def test_the_root_is_still_written_last_with_row_facts(store, monkeypatch):
    # the public-feed stamps are written AFTER the path write by design (a facet, not the projection);
    # switched off here so the log holds exactly the projection write's own order
    import content.index_refresh as ir
    monkeypatch.setattr(ir, "feeds_this", lambda _r: False)
    chain = Chain(store)
    steps = _history(chain)
    client = _Recording()
    ds = DatastoreRepository(client)
    refresh_tree(store, ds, BOOK, steps[0][0], commit=steps[0][1])            # wholesale
    assert client.log[-1] == _BOOK_KIND and client.log.count(_BOOK_KIND) == 1
    client.log.clear()
    refresh_tree(store, ds, BOOK, steps[1][0], commit=steps[1][1])            # delta
    assert client.log[-1] == _BOOK_KIND and client.log.count(_BOOK_KIND) == 1


def test_a_repository_that_does_not_declare_row_facts_gets_the_old_write(store):
    class Old:
        def __init__(self):
            self.inner = InMemoryRepository()

        def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None):
            self.inner.put_book(book_uuid, root_kuri=root_kuri, paths=paths, ytypes=ytypes, sizes=sizes)

        def refresh_paths(self, book_uuid, *, root_kuri, upserts, removals, ytypes=None, sizes=None):
            self.inner.refresh_paths(book_uuid, root_kuri=root_kuri, upserts=upserts, removals=removals,
                                     ytypes=ytypes, sizes=sizes)

        def root_kuri(self, book_uuid):
            return self.inner.root_kuri(book_uuid)

        def book_facts(self, book_uuid):
            return self.inner.book_facts(book_uuid)

    chain = Chain(store)
    old = Old()
    _live(store, old, _history(chain))                 # no TypeError: the new keywords are not sent
    assert old.inner.path_facts(BOOK, "/urls/vig/c.yobj")["created_commit"] is None


def test_the_tee_takes_row_facts_to_its_local_index_only(store):
    from content.index_sync import TeeRepository

    class Mirror:
        def __init__(self):
            self.calls = []

        def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None):
            self.calls.append("put_book")

        supports_incremental_refresh = False

    local, mirror = InMemoryRepository(), Mirror()
    tee = TeeRepository(local, [mirror])
    chain = Chain(store)
    steps = _history(chain)
    refresh_tree(store, tee, BOOK, steps[0][0], commit=steps[0][1])
    assert mirror.calls == ["put_book"]
    assert local.path_facts(BOOK, "/urls/vig/c.yobj") is None
    assert local.path_facts(BOOK, "/uploads/raw.bin")["created_commit"] == steps[0][1]


def test_a_tee_over_a_no_delta_mirror_never_writes_root_last(store):
    """Round-3 survivor p9: `writes_root_last` must keep its `supports_delta` condition. Without it a
    Tee + Remote refresh would send the master `put_book(root_kuri=None)` — a body its route refuses
    (`root_kuri: str`) — and then `set_root`, which the mirror has none of; the master would silently stop
    receiving the projection from the first refresh onward."""
    from content.index_refresh import writes_root_last
    from content.index_sync import TeeRepository

    class Mirror:
        def __init__(self):
            self.roots = []

        def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None, ancestry=None,
                     commit=None):
            self.roots.append(root_kuri)

        supports_incremental_refresh = False
        projects_row_facts = True                    # a RemoteIndexRepository declares the facts too

    local, mirror = InMemoryRepository(), Mirror()
    tee = TeeRepository(local, [mirror])
    assert writes_root_last(local) and hasattr(tee, "set_root")
    assert not writes_root_last(tee)                  # the pair takes no delta: each write carries its root
    chain = Chain(store)
    steps = _history(chain)
    for root, kuri in steps[:2]:
        refresh_tree(store, tee, BOOK, root, commit=kuri)
    assert mirror.roots == [steps[0][0], steps[1][0]]   # never None: the master's route takes a root
    assert local.root_kuri(BOOK) == steps[1][0]


# ---- the adopt lane (index service) -------------------------------------------------------------------------

def test_the_adopt_lane_stamps_each_coalesced_commit_and_carries_the_facts(store, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from content.index_refresh import delta_rows, full_projection, full_rows, project_delta
    from index.projection_cascade import ADOPT_ROUTE, InProcessEnqueuer, add_cascade_routes

    chain = Chain(store)
    steps = _history(chain)
    repo = DatastoreRepository(InMemoryDatastore())
    app = FastAPI()
    enq = InProcessEnqueuer()
    add_cascade_routes(app, repository=repo, store_factory=lambda b: store, enqueuer=enq,
                       authorize_event=lambda *a: True, project_delta=project_delta,
                       full_projection=full_projection, delta_rows=delta_rows, full_rows=full_rows,
                       landed_steps=landed_steps)
    client = TestClient(app)
    hdr = {"X-AppEngine-QueueName": "index-projection"}

    def adopt(root, head):
        r = client.post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": root, "commit_kuri": head},
                        headers=hdr)
        assert r.status_code == 200, r.text

    adopt(steps[0][0], steps[0][1])
    adopt(steps[3][0], steps[3][1])                     # three commits coalesced into one adopt
    live = _live(store, InMemoryRepository(), steps)
    assert repo.book_facts(BOOK) == live
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["ytype"] == BASE_NOTE           # facts carried too


def test_the_adopt_lane_rebuild_prunes_rather_than_removing_the_book(store, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from content.index_refresh import delta_rows, full_projection, full_rows, project_delta
    from index.projection_cascade import ADOPT_ROUTE, InProcessEnqueuer, add_cascade_routes

    chain = Chain(store)
    steps = _history(chain)
    repo = InMemoryRepository()
    refresh_tree(store, repo, BOOK, steps[0][0], commit=steps[0][1])
    repo.set_root(BOOK, "blake3://" + "ee" * 32)         # a base whose tree is not in the store

    def no_delta(*_a, **_k):
        raise RuntimeError("base unreadable")

    app = FastAPI()
    add_cascade_routes(app, repository=repo, store_factory=lambda b: store, enqueuer=InProcessEnqueuer(),
                       authorize_event=lambda *a: True, project_delta=project_delta,
                       full_projection=full_projection, delta_rows=no_delta, full_rows=full_rows,
                       landed_steps=landed_steps)
    r = TestClient(app).post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": steps[1][0],
                                                "commit_kuri": steps[1][1]},
                             headers={"X-AppEngine-QueueName": "index-projection"})
    assert r.status_code == 200, r.text
    b = repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj")
    assert (b["created_commit"], b["changed_commit"]) == (steps[0][1], steps[0][1])   # kept, not restamped
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert (a["created_commit"], a["changed_commit"]) == (steps[0][1], steps[1][1])
    assert repo.root_kuri(BOOK) == steps[1][0]


# ---- the resident watcher's lane (`ops/watch-channels.py` → `checkpoint.reconcile_anchor`) ----------------

def test_reconcile_anchor_stamps_rows_with_the_anchored_commit(store, repo):
    from content.checkpoint import reconcile_anchor

    chain = Chain(store)
    steps = _history(chain)
    for root, kuri in steps:
        reconcile_anchor(store, repo, BOOK, 21, anchored_root=root, anchored_commit=kuri)
    assert repo.book_facts(BOOK) == _live(store, InMemoryRepository(), steps)


def test_an_unreadable_intermediate_tree_collapses_the_replay_instead_of_wedging(store, repo):
    import os

    chain = Chain(store)
    steps = _history(chain)
    refresh_tree(store, repo, BOOK, steps[0][0], commit=steps[0][1])
    # c2's tree loses a folder blob that c3/c4 do not share (the /journal/vig/2026-09/10 folder with a2+b1)
    from content.navigate import resolve
    lost = resolve(store, steps[1][0], "/journal/vig/2026-09/10")
    assert lost != resolve(store, steps[2][0], "/journal/vig/2026-09/10")
    os.remove(store.backend._path(lost))
    stats: dict = {}
    refresh_tree(store, repo, BOOK, steps[3][0], commit=steps[3][1], verify_leaves=True, stats=stats)
    assert repo.root_kuri(BOOK) == steps[3][0]
    # the collapsed step stamps what it moved with the head (an upper bound), and keeps created_*
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert (a["created_commit"], a["changed_commit"]) == (steps[0][1], steps[3][1])


# ---- IX1b gate round 1 --------------------------------------------------------------------------------------

def test_a_leaf_an_INTERMEDIATE_commit_added_is_verified_before_anything_is_written(tmp_path, repo):
    """The gate's finding 1: a coalesced refresh HEAD-checked only the final step's leaves, so a leaf an
    earlier commit added — still projected at `to_root` — was never checked, and `/lost.txt` was served.
    Every leaf still projected at the end is checked, BEFORE the first write."""
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    elsewhere = ContentStore(LocalDirBackend(tmp_path / "x"))
    chain = Chain(store)
    r0, c0 = chain.commit({"/seed.txt": (b"s", None)})
    refresh_tree(store, repo, BOOK, r0, verify_leaves=True, commit=c0)
    before = repo.book_facts(BOOK)
    chain.commit({"/seed.txt": (b"s", None), "/lost.txt": (b"L", None)},
                 missing={"/lost.txt"}, elsewhere=elsewhere)
    r2, c2 = chain.commit({"/seed.txt": (b"s", None), "/lost.txt": (b"L", None), "/b.txt": (b"b", None)},
                          missing={"/lost.txt"}, elsewhere=elsewhere)
    assert len(landed_steps(store, r0, r2, c2)) == 2
    from content.index_refresh import RefreshIntegrityError
    for commit in (None, c2):                             # one delta, and the two-step replay
        with pytest.raises(RefreshIntegrityError) as e:
            refresh_tree(store, repo, BOOK, r2, verify_leaves=True, commit=commit)
        assert e.value.kind == "missing_leaf"
        assert repo.root_kuri(BOOK) == r0                 # the book stays at its last good root…
        assert repo.book_facts(BOOK) == before            # …and NOTHING was written, not even step one


def test_a_malformed_committed_at_is_unknown_and_never_wedges_the_refresh(store, repo):
    from content.index_refresh import commit_stamp, valid_committed_at
    assert valid_committed_at("2026-09-28T01:00:00Z") == "2026-09-28T01:00:00Z"
    for bad in (None, 12, "", "t1", "x" * 2000, ["2026-09-28"], "2026-09-28T01:00:00Z" + " " * 60):
        assert valid_committed_at(bad) is None, bad
    assert commit_stamp("blake3://c", {"committed_at": "x" * 5000}) == {"kuri": "blake3://c",
                                                                          "committed_at": None}
    # a writer-controlled commit with a huge time lands the rows (time unknown) instead of failing
    leaves = [Leaf(path="/a.txt", kuri=store.put(b"a"), size=1)]
    root = cascade(leaves, store).root_kuri
    c = {"ytype": "/ytypes/commit/", "root_kuri": root, "committed_at": "9" * 5000, "seq": 0}
    ck = store.put(canonical_json(c).encode("utf-8"))
    refresh_tree(store, repo, BOOK, root, commit=ck)
    a = repo.path_facts(BOOK, "/a.txt")
    assert (a["created_commit"], a["created_at"]) == (ck, None)
    # …and the repository refuses an unbounded stamp even from a caller that skipped validation
    repo.refresh_paths(BOOK, root_kuri=root, upserts={"/z.txt": "blake3://" + "11" * 32}, removals=[],
                       commit={"kuri": "blake3://c", "committed_at": "y" * 5000})
    assert repo.path_facts(BOOK, "/z.txt")["created_at"] is None


def test_an_unstamped_writer_first_then_a_stamped_delta_fills_the_stamp_but_never_overwrites(store, repo):
    """The gate's finding 4 (defence): a same-kuri row in a DELTA whose stamp is unknown takes the commit;
    a present stamp is kept; a wholesale write never fills (it would stamp every old row with today)."""
    chain = Chain(store)
    steps = _history(chain)
    _live(store, repo, steps[:1])
    kuri = repo.path_facts(BOOK, "/urls/vig/c.yobj")
    assert kuri is None
    rows = __import__("content.index_refresh", fromlist=["delta_rows"]).delta_rows(store, steps[0][0], steps[1][0])
    # the unstamped writer lands first (root moves, no commit)…
    repo.refresh_paths(BOOK, root_kuri=steps[1][0], upserts=rows["upserts"], removals=rows["removals"],
                       ytypes=rows["ytypes"], sizes=rows["sizes"])
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["created_commit"] is None
    # …and the stamped delta over the same kuris fills
    stamp = {"kuri": steps[1][1], "committed_at": chain.at(1)}
    assert "/urls/vig/c.yobj" in rows["added"] and "/journal/vig/2026-09/10/a.yobj" not in rows["added"]
    repo.refresh_paths(BOOK, root_kuri=steps[1][0], upserts=rows["upserts"], removals=[],
                       ytypes=rows["ytypes"], sizes=rows["sizes"], ancestry=rows["ancestry"], commit=stamp,
                       added=rows["added"])
    c = repo.path_facts(BOOK, "/urls/vig/c.yobj")
    assert (c["created_commit"], c["changed_commit"]) == (steps[1][1], steps[1][1])
    a = repo.path_facts(BOOK, "/journal/vig/2026-09/10/a.yobj")
    assert (a["created_commit"], a["changed_commit"]) == (steps[0][1], steps[1][1])   # created kept
    # a present stamp is never overwritten
    repo.refresh_paths(BOOK, root_kuri=steps[1][0], upserts={"/urls/vig/c.yobj": rows["upserts"]["/urls/vig/c.yobj"]},
                       removals=[], commit={"kuri": "blake3://" + "99" * 32, "committed_at": chain.at(3)})
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["changed_commit"] == steps[1][1]
    # a wholesale write never fills: a pre-IX1b row stays unknown
    fresh = type(repo)() if not isinstance(repo, (SqliteRepository, DatastoreRepository)) else None
    if fresh is not None:
        _pre_ix1b(store, fresh, steps[0][0])
        from content.index_refresh import full_rows
        full = full_rows(store, steps[0][0])
        fresh.put_book(BOOK, root_kuri=steps[0][0], paths=full["upserts"], ytypes=full["ytypes"],
                       sizes=full["sizes"], commit={"kuri": steps[0][1], "committed_at": chain.at(0)})
        assert fresh.path_facts(BOOK, "/uploads/raw.bin")["created_commit"] is None


class _Racy(InMemoryDatastore):
    """A Datastore fake that runs `live()` at a chosen point of the backfill's per-row write."""

    def __init__(self):
        super().__init__()
        self.before_update = None                 # fires once, just before the first conditional write
        self.after_update = None                  # fires once, just after it

    def update_if(self, *a, **k):
        h, self.before_update = self.before_update, None
        if h:
            h()
        out = super().update_if(*a, **k)
        h, self.after_update = self.after_update, None
        if h:
            h()
        return out


def _race_rows():
    return {p: {"kuri": k, "ytypes": [], "created_commit": "blake3://c1", "created_at": "t1",
                "changed_commit": "blake3://c1", "changed_at": "t1"}
            for p, k in (("/a", "blake3://a1"), ("/b", "blake3://b1"))}


@pytest.mark.parametrize("when", ["before_update", "after_update"])
def test_the_datastore_backfill_never_reverts_a_row_a_live_refresh_moved(when):
    """The gate's finding 2: `put_row_facts` wrote a STALE full entity back from its snapshot, so an adopt
    that moved `/b` between the snapshot and the write was reverted — root r2, `/b` at b1. Each row is now
    written conditionally on its CURRENT kuri, patching only the fact properties."""
    client = _Racy()
    repo = DatastoreRepository(client)
    repo.put_book(BOOK, root_kuri="blake3://r1",
                  paths={"/": "blake3://r1", "/a": "blake3://a1", "/b": "blake3://b1"})

    def live():
        repo.refresh_paths(BOOK, root_kuri="blake3://r2", upserts={"/": "blake3://r2", "/b": "blake3://b2"},
                           removals=[], commit={"kuri": "blake3://c2", "committed_at": "t2"})
    setattr(client, when, live)
    n = repo.put_row_facts(BOOK, _race_rows())
    b = client.fetch(_PATH_KIND, "/b", ancestor=(_BOOK_KIND, BOOK))
    assert repo.root_kuri(BOOK) == "blake3://r2"
    assert (b["kuri"], b["changed_commit"]) == ("blake3://b2", "blake3://c2")
    a = client.fetch(_PATH_KIND, "/a", ancestor=(_BOOK_KIND, BOOK))
    assert (a["kuri"], a["created_commit"]) == ("blake3://a1", "blake3://c1")   # the untouched row IS stated
    assert n == 1
    assert client.before_update is None and client.after_update is None     # the live write DID run


def test_update_if_patches_only_the_named_properties():
    client = InMemoryDatastore()
    client.upsert("K", "n", {"kuri": "k1", "visibility": "public", "x": 1}, ancestor=("B", "b"))
    assert not client.update_if("K", "n", ancestor=("B", "b"), expect={"kuri": "k2"}, patch={"x": 2})
    assert client.update_if("K", "n", ancestor=("B", "b"), expect={"kuri": "k1"}, patch={"x": 2, "y": None})
    assert client.fetch("K", "n", ancestor=("B", "b")) == {"kuri": "k1", "visibility": "public", "x": 2}
    assert not client.update_if("K", "missing", ancestor=("B", "b"), expect={}, patch={"x": 1})


def test_reproject_keeps_the_row_facts(store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from content.index_refresh import delta_rows, full_projection, full_rows, project_delta
    from index.projection_cascade import InProcessEnqueuer, REPROJECT_ROUTE, add_cascade_routes

    chain = Chain(store)
    steps = _history(chain)
    repo = DatastoreRepository(InMemoryDatastore())
    _live(store, repo, steps)
    before = repo.book_facts(BOOK)
    app = FastAPI()
    add_cascade_routes(app, repository=repo, store_factory=lambda b: store, enqueuer=InProcessEnqueuer(),
                       authorize_event=lambda *a: True, project_delta=project_delta,
                       full_projection=full_projection, delta_rows=delta_rows, full_rows=full_rows,
                       landed_steps=landed_steps)
    r = TestClient(app).post(REPROJECT_ROUTE, json={"book_uuid": BOOK, "root_kuri": steps[-1][0]},
                             headers={"X-AppEngine-QueueName": "index-projection"})
    assert r.status_code == 200, r.text
    assert repo.book_facts(BOOK) == before
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["ytype"] == BASE_NOTE


def test_the_w2_push_carries_the_row_facts_signed_to_the_master(store):
    """A push that lands before the adopt sets the master's root, so the adopt answers `current`; the push
    must therefore carry the stamps itself. They ride inside the signed digest."""
    from content.index_refresh import projection_rows
    from content.index_sync import projection_kuri

    chain = Chain(store)
    steps = _history(chain)
    rows = projection_rows(store, steps[1][0], head_commit_kuri=chain.head)   # head c4, root r2
    assert rows["commit"] == {"kuri": steps[1][1], "committed_at": chain.at(1)}
    assert rows["ancestry"]["/urls/vig/c.yobj"] == [BASE_NOTE, BASE]
    plain = projection_kuri(steps[1][0], rows["upserts"], rows["ytypes"], rows["sizes"])
    signed = projection_kuri(steps[1][0], rows["upserts"], rows["ytypes"], rows["sizes"],
                             rows["ancestry"], rows["commit"])
    assert plain != signed                                  # the facts are covered by the signature
    assert projection_kuri(steps[1][0], rows["upserts"], rows["ytypes"], rows["sizes"], {}, {}) == plain


def test_fill_gives_a_REFILED_row_its_changed_commit_but_never_a_creation_time(repo):
    """Gate round 2, finding 4a: filling `created_*` on a MODIFIED row wrote the re-filing commit as its
    creation time — wrong, not unknown. Only a path this delta ADDED gets `created_*` filled."""
    k1, k2 = "blake3://" + "a1" * 32, "blake3://" + "a2" * 32
    repo.put_book(BOOK, root_kuri="blake3://r1", paths={"/": "blake3://r1", "/old.txt": k1})   # pre-IX1b
    # an unstamped writer re-files it, then the stamped delta arrives over the same kuri
    repo.refresh_paths(BOOK, root_kuri="blake3://r2", upserts={"/": "blake3://r2", "/old.txt": k2}, removals=[])
    stamp = {"kuri": "blake3://c2", "committed_at": "2026-09-28T02:00:00Z"}
    repo.refresh_paths(BOOK, root_kuri="blake3://r2", upserts={"/old.txt": k2, "/new.txt": k1}, removals=[],
                       commit=stamp, added=["/new.txt"])
    old = repo.path_facts(BOOK, "/old.txt")
    assert (old["created_commit"], old["created_at"]) == (None, None)            # unknown, for the backfill
    assert (old["changed_commit"], old["changed_at"]) == ("blake3://c2", "2026-09-28T02:00:00Z")
    new = repo.path_facts(BOOK, "/new.txt")
    assert new["created_commit"] == new["changed_commit"] == "blake3://c2"


def test_a_rebuild_never_fills_a_pre_IX1b_rows_stamps(store):
    """Gate round 2, finding 3: the adopt's unreadable-base rebuild and `reproject` upsert the WHOLE book;
    filling there would stamp every never-stamped row with today's commit."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from content.index_refresh import delta_rows, full_projection, full_rows, project_delta
    from index.projection_cascade import (ADOPT_ROUTE, InProcessEnqueuer, REPROJECT_ROUTE,
                                          add_cascade_routes)

    chain = Chain(store)
    steps = _history(chain)
    for route in ("adopt", "reproject"):
        repo = InMemoryRepository()
        _pre_ix1b(store, repo, steps[0][0])                    # every row unstamped
        repo.set_root(BOOK, "blake3://" + "ee" * 32)           # an unreadable base → the rebuild

        def no_delta(*_a, **_k):
            raise RuntimeError("base unreadable")
        app = FastAPI()
        add_cascade_routes(app, repository=repo, store_factory=lambda b: store,
                           enqueuer=InProcessEnqueuer(), authorize_event=lambda *a: True,
                           project_delta=project_delta, full_projection=full_projection,
                           delta_rows=no_delta, full_rows=full_rows, landed_steps=landed_steps)
        hdr = {"X-AppEngine-QueueName": "index-projection"}
        if route == "adopt":
            r = TestClient(app).post(ADOPT_ROUTE, json={"book_uuid": BOOK, "to_root": steps[1][0],
                                                        "commit_kuri": steps[1][1]}, headers=hdr)
        else:
            r = TestClient(app).post(REPROJECT_ROUTE, json={"book_uuid": BOOK, "root_kuri": steps[1][0]},
                                     headers=hdr)
        assert r.status_code == 200, r.text
        raw = repo.path_facts(BOOK, "/uploads/raw.bin")            # unchanged between r1 and r2
        assert (raw["created_commit"], raw["changed_commit"]) == (None, None), route
        assert repo.path_facts(BOOK, "/journal/vig/2026-09/10/b.yobj")["created_commit"] is None, route


def test_a_wholesale_refresh_never_fills_a_pre_IX1b_rows_stamps(store, repo):
    chain = Chain(store)
    steps = _history(chain)
    _pre_ix1b(store, repo, steps[0][0])
    refresh_tree(store, repo, BOOK, steps[1][0], from_root=None, commit=steps[1][1])   # wholesale
    raw = repo.path_facts(BOOK, "/uploads/raw.bin")
    assert (raw["created_commit"], raw["changed_commit"]) == (None, None)
    assert repo.path_facts(BOOK, "/urls/vig/c.yobj")["created_commit"] == steps[1][1]   # the new row IS stamped


def _post_bytes(at):
    import json
    return json.dumps({"ytype": "/ytypes/timeline_post/", "posted_at": at, "visibility": "public",
                       "caption": "hi"}).encode()


@pytest.mark.parametrize("fail_on", [1, 2])
def test_a_transient_write_error_mid_replay_never_loses_a_public_post_from_the_feed(store, fail_on):
    """Gate round 2, finding 1: each step used to be written with its intermediate root, so a transient
    error on step 2 left the root at R1; the retry planned only R1→R2 and the post step 1 wrote (clearing
    its feed stamp) was never re-derived. Root-last: the root moves once, after the feed."""
    class Flaky(InMemoryRepository):
        n, fail = 0, None

        def refresh_paths(self, *a, **k):
            Flaky.n += 1
            if Flaky.n == Flaky.fail:
                raise RuntimeError("transient write error")
            return super().refresh_paths(*a, **k)

    repo = Flaky()
    chain = Chain(store)
    r0, c0 = chain.commit({"/seed.txt": (b"s", None)}, at="2026-01-01T00:00:00Z")
    refresh_tree(store, repo, BOOK, r0, commit=c0)
    base_calls = Flaky.n
    r1, c1 = chain.commit({"/seed.txt": (b"s", None), "/p/a.yobj": (_post_bytes("2026-01-02T00:00:00Z"), None)},
                          at="2026-01-02T00:00:00Z")
    r2, c2 = chain.commit({"/seed.txt": (b"s", None), "/p/a.yobj": (_post_bytes("2026-01-02T00:00:00Z"), None),
                           "/b.txt": (b"b", None)}, at="2026-01-03T00:00:00Z")
    Flaky.fail = base_calls + fail_on
    with pytest.raises(RuntimeError):
        refresh_tree(store, repo, BOOK, r2, commit=c2)
    assert repo.root_kuri(BOOK) == r0                        # the root never moved
    refresh_tree(store, repo, BOOK, r2, commit=c2)           # the retry
    assert repo.root_kuri(BOOK) == r2
    assert [r["path"] for r in repo.public_feed()[0]] == ["/p/a.yobj"]
    post, b = repo.path_facts(BOOK, "/p/a.yobj"), repo.path_facts(BOOK, "/b.txt")
    assert (post["created_commit"], post["changed_commit"]) == (c1, c1)      # its own commit…
    assert (b["created_commit"], b["changed_commit"]) == (c2, c2)            # …and this one's


def test_committed_at_is_normalized_to_utc_seconds_and_sorts_chronologically():
    from content.index_refresh import valid_committed_at as v
    assert v("2026-09-28T09:00:00+08:00") == "2026-09-28T01:00:00Z"
    assert v("2026-09-28T01:00:00.750000+00:00") == "2026-09-28T01:00:00Z"
    assert v("2026-09-28T01:00:00Z") == "2026-09-28T01:00:00Z"
    for unknown in ("2026-09-28", "2026-09-28T01:00:00", "2026-09-28 01:00"):   # date-only / naive
        assert v(unknown) is None, unknown
    raw = ["2026-09-28T09:30:00+08:00", "2026-09-28T01:00:05Z", "2026-09-27T23:59:59-02:00",
           "2026-09-28T01:00:00.999+00:00"]
    normalized = [v(t) for t in raw]
    from datetime import datetime
    chrono = sorted(raw, key=lambda t: datetime.fromisoformat(t))
    assert sorted(normalized) == [v(t) for t in chrono]      # lexical order IS time order (IX2's sort)
