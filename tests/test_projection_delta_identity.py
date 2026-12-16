"""Cross-service: `TreeBook`'s projection write is a DELTA (`Repository.refresh_paths`) rather than a
whole-book DELETE-then-re-INSERT (`put_book`), and this pins the only thing that makes that safe — the
repository ends up in EXACTLY the state the wholesale write left it in.

Byte-identity is asserted over the repository's OWN read surface (root, every path, every kuri, and each
entry's `is_folder`/`ytype`/`size`), against all three impls, after a script that exercises every write
verb `_write_through` is reached from: `file`, `file_many`/`ingest_many`, `apply_leaves`, `apply_mounts`
(mount AND un-mount), `graft_shortcuts`, and a `load()` rebase to an EARLIER root.

The removals are the point. A wholesale write could not leave a stale path behind — it deleted everything
first — so nothing in the old path ever had to compute what should DISAPPEAR: a retired leaf, a folder
emptied and therefore pruned out of the tree, a grafted subtree un-mounted, a rebase to a root that
predates half the book. A delta that misses one of those leaves a path in the index that resolves to a
kuri the book no longer reaches, and every read of it succeeds — wrongly. So the script deletes, prunes,
un-mounts and rebases, and the comparison is the whole repository, not a sample of it.

Content kuris are made reproducible across the two runs by seeding `content.crypto`'s nonce source
deterministically (`seal` is randomized by design), so the two repositories can be compared value-for-
value rather than shape-for-shape."""
import hashlib

import pytest

from content import crypto
from content.archiver import Archiver
from content.store import ContentStore, LocalDirBackend
from content.tree import LIST_YTYPE
from content.treebook import TreeBook
from index.datastore_repository import DatastoreRepository, InMemoryDatastore
from index.repository import InMemoryRepository, SqliteRepository

BOOK = "BK"
#: A fixed content key: `generate_key` draws from OpenSSL, not from the nonce source seeded below, so
#: a per-run key would make the two runs incomparable for a reason that has nothing to do with the delta.
KEY = bytes(range(32))


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer, idempotent=False):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


class _NoDelta:
    """The OLD write face: a repository with no `refresh_paths` at all. Doubles as the fixture for the
    fallback an impl without an incremental endpoint must still get."""

    def __init__(self, inner):
        self._inner = inner

    def __getattr__(self, name):
        if name == "refresh_paths":
            raise AttributeError(name)
        return getattr(self._inner, name)


@pytest.fixture
def deterministic_nonces(monkeypatch):
    """`seal` draws a fresh random nonce per call, so identical plaintext yields different kuris and two
    runs of the same script are not comparable. Seed the draw from a counter (reset between runs) and the
    whole book — leaves, folders, roots — becomes a pure function of the script."""
    state = {"n": 0}

    def _urandom(n):
        state["n"] += 1
        return hashlib.blake2b(str(state["n"]).encode(), digest_size=n).digest()

    monkeypatch.setattr(crypto.os, "urandom", _urandom)
    return lambda: state.update(n=0)


def _new_repo(kind, tmp_path, tag):
    if kind == "mem":
        return InMemoryRepository()
    if kind == "sqlite":
        return SqliteRepository(str(tmp_path / f"i-{tag}.db"))
    return DatastoreRepository(InMemoryDatastore())


def _dump(repo, book=BOOK):
    """The repository's ENTIRE observable state for a book: its root, and every stored entry with the
    facts a reader can see. Read through `children`, because that is what surfaces `is_folder` — the
    derived flag a delta maintains by restamping touched parents rather than recomputing wholesale."""
    out = {"root": repo.root_kuri(book), "paths": sorted(repo.paths(book)), "entries": {},
           "by_ytype": {}}
    seen, queue = set(), ["/"]
    while queue:
        folder = queue.pop()
        if folder in seen:
            continue
        seen.add(folder)
        rows, _after = repo.children(book, folder, limit=1000)
        for row in rows:
            out["entries"][row["path"]] = {k: row.get(k) for k in
                                           ("kuri", "is_folder", "ytype", "size")}
            if row.get("is_folder"):
                queue.append(row["path"])
    # And through the QUERY the carried facts exist for. A stale `ytype` left on an entry whose kuri did
    # not move is invisible to a path→kuri comparison and is exactly what `entries_by_ytype` answers
    # from, so the projection is not proven identical until this is.
    for ytype in sorted({e["ytype"] for e in out["entries"].values() if e.get("ytype")}):
        rows, _after = repo.entries_by_ytype(book, ytype, limit=1000)
        out["by_ytype"][ytype] = sorted(r["path"] for r in rows)
    return out


def _drive(tmp_path, repo, tag, after_step=None):
    """Every write verb that reaches `_write_through`, in one book, ending on a rebase. `after_step` is
    called after EACH write — the comparison has to happen at every step, not only at the end: a delta
    that leaves a stale fact behind is corrected by the NEXT write that touches the path, so an
    end-state comparison can pass over a projection that was wrong for the whole run."""
    store = ContentStore(LocalDirBackend(tmp_path / f"store-{tag}"))
    key = KEY

    origin = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid="ORIGIN")
    origin.file("/inner/x.txt", b"ex", key=key, signer="s")
    origin.file("/inner/y.txt", b"why", key=key, signer="s")
    sub = origin.resolve("/inner")

    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)
    st = {}

    def _early(): st["early"] = b.root_kuri            # the rebase target, kept for later

    steps = [
        lambda: b.file("/docs/a.txt", b"alpha", key=key, signer="s"),
        lambda: b.file("/docs/b.txt", b"bravo", key=key, signer="s"),
        lambda: b.file("/media/c.bin", b"charlie", key=key, signer="s"),
        _early,
        lambda: b.file("/docs/a.txt", b"alpha-again", key=key, signer="s"),   # MODIFY a path
        lambda: b.ingest_many([{"path": "/docs/d.txt", "data": b"delta", "mime_type": "text/plain"},
                               {"path": "/notes/e.txt", "data": b"echo", "mime_type": "text/plain"}],
                              key=key, signer="s"),
        # THE SAME KURI, A DIFFERENT ENTRY. Re-recording the bytes already at a path under another ytype
        # and another stated size moves the tree (the folder yObj carries both) without moving the leaf
        # kuri, so a diff on kuri alone calls this path unchanged and ships nothing.
        lambda: b.apply_leaves(add=(("/docs/a.txt", b.resolve("/docs/a.txt"), "/ytypes/post/", 4242),)),
        lambda: b.unfile("/docs/b.txt"),                           # REMOVE a leaf
        lambda: b.unfile("/media/c.bin"),                          # empties /media → the FOLDER is pruned
        lambda: b.mount_folder("/m", sub),                         # GRAFT a subtree (+ the mounts leaf)
        lambda: b.graft_shortcuts([("/cat/x.yobj", {"ytype": LIST_YTYPE, "note": "shortcut"}, 7)]),
        # the same shortcut yObj — byte-identical, so the same kuri — restated at a different size
        lambda: b.graft_shortcuts([("/cat/x.yobj", {"ytype": LIST_YTYPE, "note": "shortcut"}, 9001)]),
        lambda: b.apply_mounts(remove=("/m",)),                    # UN-GRAFT it again
        lambda: b.apply_leaves(add=(("/re/used.txt", b.resolve("/docs/a.txt"),
                                     "/ytypes/document/", 11),),
                               remove=("/docs/d.txt",)),
        lambda: b.load(st["early"]),                # REBASE to a root that predates most of the book
    ]
    for step in steps:
        step()
        if after_step is not None:
            after_step()
    return b, st["early"]


@pytest.mark.parametrize("kind", ["mem", "sqlite", "datastore"])
def test_delta_projection_is_byte_identical_to_the_wholesale_one(tmp_path, kind,
                                                                 deterministic_nonces):
    reset = deterministic_nonces
    delta_repo = _new_repo(kind, tmp_path, "delta")
    delta_steps = []
    reset()
    delta_book, _ = _drive(tmp_path, delta_repo, "delta",
                           after_step=lambda: delta_steps.append(_dump(delta_repo)))

    whole_repo = _new_repo(kind, tmp_path, "whole")
    whole_steps = []
    reset()
    whole_book, _ = _drive(tmp_path, _NoDelta(whole_repo), "whole",
                           after_step=lambda: whole_steps.append(_dump(whole_repo)))

    assert delta_book.root_kuri == whole_book.root_kuri, "the script itself must be reproducible"
    assert len(delta_steps) == len(whole_steps) > 10
    for i, (got, want) in enumerate(zip(delta_steps, whole_steps)):
        assert got == want, f"the projections diverged at step {i}"


@pytest.mark.parametrize("kind", ["mem", "sqlite", "datastore"])
def test_the_delta_run_really_took_the_delta_path(tmp_path, kind, deterministic_nonces):
    """Byte-identity proves nothing if the delta path never ran — a `put_book` on every write is trivially
    identical to itself. Count the calls: exactly ONE wholesale (the cold first projection) and a delta
    for every write after it."""
    repo = _new_repo(kind, tmp_path, "counted")
    calls = {"put_book": 0, "refresh_paths": 0}
    put, refresh = repo.put_book, repo.refresh_paths
    repo.put_book = lambda *a, **k: (calls.__setitem__("put_book", calls["put_book"] + 1), put(*a, **k))[1]
    repo.refresh_paths = lambda *a, **k: (calls.__setitem__("refresh_paths",
                                                            calls["refresh_paths"] + 1),
                                          refresh(*a, **k))[1]
    deterministic_nonces()
    _drive(tmp_path, repo, "counted")
    assert calls["put_book"] == 1, f"only the COLD projection may be wholesale: {calls}"
    assert calls["refresh_paths"] >= 8, f"every later write must be a delta: {calls}"


def test_a_delta_never_rewrites_the_whole_book(tmp_path, deterministic_nonces):
    """The win, stated as a bound: filing ONE more leaf into a book of many touches a number of paths set
    by the DEPTH of that leaf, not by the size of the book."""
    deterministic_nonces()
    repo = InMemoryRepository()
    store = ContentStore(LocalDirBackend(tmp_path / "s"))
    key = KEY
    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)
    b.file_many([{"path": f"/w{i // 20}/f{i}.txt", "data": f"body {i}".encode()} for i in range(200)],
                key=key)
    seen = {}
    repo.refresh_paths = (lambda inner: (
        lambda book_uuid, *, root_kuri, upserts, removals, ytypes=None, sizes=None, **row_facts: (
            seen.update(upserts=len(upserts), removals=len(removals)),
            inner(book_uuid, root_kuri=root_kuri, upserts=upserts, removals=removals,
                  ytypes=ytypes, sizes=sizes, **row_facts))[1]))(repo.refresh_paths)
    b.file("/w0/one-more.txt", b"one more", key=key, signer="s")
    assert len(repo.paths(BOOK)) > 200                    # the book really is large
    assert seen == {"upserts": 3, "removals": 0}          # "/", "/w0", and the new leaf. Nothing else.


def _small_book(tmp_path, repo, tag="fb"):
    store = ContentStore(LocalDirBackend(tmp_path / f"store-{tag}"))
    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)
    b.file("/one.txt", b"one", key=KEY, signer="s")
    return b


def test_a_cold_projection_is_wholesale(tmp_path, deterministic_nonces):
    """No snapshot to diff from — a fresh process, a cold index — MUST rebuild the whole book. There is
    nothing to be incremental against, and pretending otherwise would leave whatever the index already
    held for this book untouched."""
    repo = InMemoryRepository()
    repo.refresh_paths = lambda *a, **k: pytest.fail("a cold projection must not be a delta")
    _small_book(tmp_path, repo)
    assert repo.kuri_for(BOOK, "/one.txt") is not None


def test_a_repository_without_refresh_paths_still_gets_the_whole_book(tmp_path, deterministic_nonces):
    """An impl with no incremental face at all: every write stays a wholesale `put_book`, and the book
    still projects correctly."""
    inner = InMemoryRepository()
    calls = {"n": 0}
    put = inner.put_book
    inner.put_book = lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1), put(*a, **k))[1]
    b = _small_book(tmp_path, _NoDelta(inner), tag="nodelta")
    b.file("/two.txt", b"two", key=KEY, signer="s")
    assert calls["n"] == 2                                   # BOTH writes were wholesale
    assert sorted(inner.paths(BOOK)) == ["/", "/one.txt", "/two.txt"]


def test_a_repository_that_refuses_the_delta_falls_back_to_wholesale(tmp_path, deterministic_nonces):
    """`RemoteIndexRepository` HAS a `refresh_paths` and raises `NotImplementedError` from it — there is
    no delta endpoint over HTTP. Declaring the method is not the same as offering it, so the refusal is
    caught and reconciled with the idempotent wholesale write rather than propagated to the writer."""
    repo = InMemoryRepository()
    refused = {"n": 0}

    def _refuse(*_a, **_k):
        refused["n"] += 1
        raise NotImplementedError("no incremental-refresh endpoint")

    b = _small_book(tmp_path, repo, tag="refuse")
    repo.refresh_paths = _refuse
    b.file("/two.txt", b"two", key=KEY, signer="s")
    assert refused["n"] == 1                                  # it was tried
    assert sorted(repo.paths(BOOK)) == ["/", "/one.txt", "/two.txt"]   # and the write still landed whole


def test_a_base_the_repository_no_longer_holds_is_rebuilt_wholesale(tmp_path, deterministic_nonces):
    """Another writer moved the book's root under us. The snapshot this object would diff from describes
    a projection that is no longer in the repository, and a delta applied to it would leave the other
    writer's paths behind on every path the two roots happen to agree on. So the base is CHECKED, and a
    base that is not live is a wholesale rebuild."""
    repo = InMemoryRepository()
    b = _small_book(tmp_path, repo, tag="raced")
    repo.put_book(BOOK, root_kuri="blake3://someone-else", paths={"/": "blake3://someone-else",
                                                                 "/theirs.txt": "blake3://theirs"})
    calls = {"delta": 0}
    refresh = repo.refresh_paths
    repo.refresh_paths = lambda *a, **k: (calls.__setitem__("delta", calls["delta"] + 1),
                                          refresh(*a, **k))[1]
    b.file("/two.txt", b"two", key=KEY, signer="s")
    assert calls["delta"] == 0, "a stale base must not be diffed against"
    assert sorted(repo.paths(BOOK)) == ["/", "/one.txt", "/two.txt"]   # the other writer's path is gone


def test_an_unreadable_base_check_is_treated_as_no_base(tmp_path, deterministic_nonces):
    """A repository whose reads raise (a push-only mirror) cannot confirm the base. Unconfirmed is
    wholesale — never a delta on a guess."""
    repo = InMemoryRepository()
    b = _small_book(tmp_path, repo, tag="blind")
    repo.refresh_paths = lambda *a, **k: pytest.fail("an unconfirmable base must not be diffed against")
    repo.root_kuri = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("push-only mirror"))
    b.file("/two.txt", b"two", key=KEY, signer="s")
    assert sorted(InMemoryRepository.paths(repo, BOOK)) == ["/", "/one.txt", "/two.txt"]


def test_a_second_writer_does_not_strand_the_first_writers_paths(tmp_path, deterministic_nonces):
    """TWO `TreeBook`s over ONE book — the failure mode a single-process test cannot see and production
    would never report.

    Each object's delta base is its OWN last projection. When writer A advances the book and writer B
    then writes from a snapshot taken before that, B's diff describes a change between two roots of B's
    own history — and on every path those two roots AGREE about, B emits nothing. Applied to the index A
    actually left behind, "nothing" means A's value stays: a path the book no longer reaches, resolving
    to a kuri from a discarded line of history, and every read of it succeeding. The wholesale write
    could not do this — it deleted the book's paths before writing any — so the base has to be CHECKED,
    and a base the repository no longer holds is a wholesale rebuild.

    Here A files `/a-only.txt`, which B has never heard of. B must not leave it behind."""
    repo = InMemoryRepository()
    store = ContentStore(LocalDirBackend(tmp_path / "shared"))

    def _writer():
        return TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)

    b_writer = _writer()
    b_writer.file("/shared.txt", b"one", key=KEY, signer="s")     # B projects, and snapshots
    a_writer = _writer()
    a_writer.load(b_writer.root_kuri)
    a_writer.file("/a-only.txt", b"a's leaf", key=KEY, signer="s")
    assert "/a-only.txt" in repo.paths(BOOK)                      # A's write is in the index

    b_writer.file("/b-only.txt", b"b's leaf", key=KEY, signer="s")   # B writes from its STALE snapshot
    assert repo.root_kuri(BOOK) == b_writer.root_kuri
    assert sorted(repo.paths(BOOK)) == ["/", "/b-only.txt", "/shared.txt"], (
        "the index must be exactly B's tree — A's path is not in it and must not be left behind")


class _WholesaleOnlyMirror:
    """Shaped like `RemoteIndexRepository`: it DECLARES no incremental support and RAISES from
    `refresh_paths`, because there is no delta endpoint over HTTP. Its `put_book` lands in a real
    repository so the test can ask what the mirror actually holds."""

    supports_incremental_refresh = False

    def __init__(self):
        self.held = InMemoryRepository()
        self.refusals = 0

    def put_book(self, book_uuid, *, root_kuri, paths, ytypes=None, sizes=None):
        self.held.put_book(book_uuid, root_kuri=root_kuri, paths=paths, ytypes=ytypes, sizes=sizes)

    def refresh_paths(self, *_a, **_k):
        self.refusals += 1
        raise NotImplementedError("no incremental-refresh endpoint")

    def remove_book(self, book_uuid):
        self.held.remove_book(book_uuid)


def test_the_real_push_mirror_declares_that_it_cannot_take_a_delta(tmp_path):
    """The fake above is only worth anything if it has the same shape as the real thing: the capability
    is declared on the class, not inferred from the method being absent."""
    from content.index_sync import RemoteIndexRepository
    assert RemoteIndexRepository.supports_incremental_refresh is False
    assert hasattr(RemoteIndexRepository, "refresh_paths"), (
        "the point of the declaration is that the method EXISTS and still cannot serve a delta")


def test_a_tee_over_a_wholesale_only_mirror_keeps_the_mirror_current(tmp_path,
                                                                     deterministic_nonces):
    """PRODUCTION'S wiring: `TeeRepository(local, [RemoteIndexRepository])` (`Stack`, when a projection
    pusher is configured). The tee HAS a `refresh_paths` — it can route one — so a `hasattr` capability
    check passes; the mirror raises; the tee routes mirror failures to a log by design; the write-through
    sees success. The master index would then stop receiving projections from the FIRST write onward,
    silently, and the book would keep filing happily on top of it.

    A capability check that a wrapper satisfies on behalf of a backend that cannot is not a capability
    check. The tee answers for its whole fan-out, so this book goes wholesale and the mirror stays exactly
    as current as it was before deltas existed. The mirror must end up holding the book, not a prefix of
    it — in particular not a leaf that was later unfiled."""
    from content.index_sync import TeeRepository

    local, mirror = InMemoryRepository(), _WholesaleOnlyMirror()
    repo = TeeRepository(local, [mirror])
    store = ContentStore(LocalDirBackend(tmp_path / "teed"))
    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)
    for i in range(5):
        b.file(f"/f{i}.txt", f"body {i}".encode(), key=KEY, signer="s")
    b.unfile("/f2.txt")

    assert mirror.refusals == 0, "the tee must not have been asked for a delta it cannot fan out"
    assert mirror.held.root_kuri(BOOK) == b.root_kuri == local.root_kuri(BOOK)
    assert sorted(mirror.held.paths(BOOK)) == sorted(local.paths(BOOK)) == [
        "/", "/f0.txt", "/f1.txt", "/f3.txt", "/f4.txt"]
    assert mirror.held.kuri_for(BOOK, "/f2.txt") is None, "the unfiled leaf must not survive on the master"


def test_a_tee_over_delta_capable_backends_still_takes_the_delta(tmp_path, deterministic_nonces):
    """The converse, so the fix is a capability check and not a blanket retreat: when every backend
    behind the tee can take a delta, the delta is still taken."""
    from content.index_sync import TeeRepository

    local, mirror = InMemoryRepository(), InMemoryRepository()
    repo = TeeRepository(local, [mirror])
    calls = {"n": 0}
    inner = local.refresh_paths
    local.refresh_paths = lambda *a, **k: (calls.__setitem__("n", calls["n"] + 1), inner(*a, **k))[1]
    store = ContentStore(LocalDirBackend(tmp_path / "teed2"))
    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7, book_uuid=BOOK, repository=repo)
    b.file("/one.txt", b"one", key=KEY, signer="s")
    b.file("/two.txt", b"two", key=KEY, signer="s")
    assert calls["n"] == 1                                   # cold wholesale, then a delta
    assert sorted(mirror.paths(BOOK)) == ["/", "/one.txt", "/two.txt"]
