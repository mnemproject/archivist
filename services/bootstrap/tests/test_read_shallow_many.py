"""LN5: `KilaiLocal.read_shallow_many` — ONE way to read many leaves.

`read_shallow` per path, byte-for-byte, in at most two batch round trips: the leaves in one
`ContentStore.read_batch`, the content they point at (when it lives elsewhere) in a second, then unseal.
`read_shallow` is the same core with batching off. Counted at the backend under the verifying store, so
"once" and "zero" are measured in both directions.

Over the same shallow wiring as `test_kilai_local.py`: an origin DATA book whose leaves are stack-filed
POINTER leaves (a cleartext yObj whose `source.ypath` names the sealed content), plus a kilai-staged leaf
that IS its sealed content.
"""
import os
import sys
from collections import Counter

import pytest

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content import navigate  # noqa: E402
from content.crypto import DecryptionError, generate_key  # noqa: E402
from content.files import ypath_for  # noqa: E402
from content.kilai import KilaiLocal, ShallowReads  # noqa: E402
from content.navigate import NotInTree  # noqa: E402
from content.store import ContentStore  # noqa: E402
from content.tree import canonical_json  # noqa: E402

T1, T2, T3 = "2026-07-06T10:00:00Z", "2026-07-06T11:00:00Z", "2026-07-06T12:00:00Z"
KEY = generate_key()
CID = 1
POINTERS = {"/docs/a.txt": b"alpha", "/docs/c.txt": b"gamma", "/notes/n.txt": b"nu"}
STAGED = {"/docs/b.txt": b"beta", "/notes/m.txt": b"mu"}
EVERY = {**POINTERS, **STAGED}


def _stack(chain, tmp_path, name, factory=None):
    cfg = default_config("local", storage_dir=str(tmp_path / name),
                         index_db_path=str(tmp_path / f"{name}-i.db"), inventory_channel_id=CID)
    return build_stack(cfg, chain_client=chain, content_key=KEY, content_backend_factory=factory)


@pytest.fixture
def book(tmp_path):
    """A shallow worktree over an origin with POINTER leaves (stack-filed) and STAGED leaves (kilai)."""
    from content.store import CachingProxyBackend, LocalDirBackend
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    origin = _stack(chain, tmp_path, "origin")
    for i, (p, data) in enumerate(POINTERS.items()):
        origin.commit("BK", p, data, CID, key=KEY, signer="op", committed_at=f"2026-07-06T09:0{i}:00Z")
    factory = lambda bu: CachingProxyBackend(                              # noqa: E731
        LocalDirBackend(str(tmp_path / "cache" / bu)), origin.book_store(bu).backend)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin,
                          local_stack=_stack(chain, tmp_path, "local", factory), key=KEY,
                          project_path=str(tmp_path / "p.json"), signer="op", shallow=True)
    for p, data in STAGED.items():
        kl.stage(p, data, recorded_at=T2)
    assert kl.push_shallow(signer="op", committed_at=T3).kind == "fast_forward"
    root = kl.root_kuri
    store = kl._proxy_store()
    leaves = {p: navigate.resolve(store, root, p) for p in EVERY}
    content = {p: kl._content_kuri(store, k) for p, k in leaves.items()}
    # the fixture is what it says: the stack-filed leaves point elsewhere, the staged ones do not
    assert all(content[p] != leaves[p] for p in POINTERS)
    assert all(content[p] == leaves[p] for p in STAGED)
    return kl, root, leaves, content


class _Counting:
    """A backend under the verifying `ContentStore`: counts per-object `read`s and `read_batch` calls.
    `batch=False` has NO batch route (a local backend's shape). `tamper={kuri: bytes}` answers those
    kuris from the batch with the given bytes instead of theirs."""

    def __init__(self, inner, *, batch=True, tamper=None):
        self._inner, self._batch, self._tamper = inner, batch, dict(tamper or {})
        self.reads, self.batches = [], []

    def read(self, kuri):
        self.reads.append(kuri)
        return self._inner.read(kuri)

    def __getattr__(self, name):
        if name == "read_batch":
            if not self._batch:
                raise AttributeError(name)
            return self._read_batch
        return getattr(self._inner, name)

    def _read_batch(self, kuris):
        kuris = list(kuris)
        self.batches.append(kuris)
        return {k: self._tamper.get(k) or self._inner.read(k) for k in kuris}


def _count(monkeypatch, kl, **kw):
    real = kl._proxy_store()
    backend = _Counting(real.backend, **kw)
    counted = ContentStore(backend, real.hasher, shared=real.shared)
    monkeypatch.setattr(kl, "_proxy_store", lambda: counted)
    return backend


def test_BYTES_EQUAL_read_shallow_for_staged_AND_pointer_leaves(book):
    kl, root, leaves, _content = book
    expected = {p: kl.read_shallow(p, root=root) for p in EVERY}
    assert expected == EVERY                                          # and read_shallow is right
    by_path = kl.read_shallow_many(list(EVERY), root=root)
    by_leaf = kl.read_shallow_many(leaves, root=root)
    assert isinstance(by_path, ShallowReads)
    assert dict(by_path) == expected == dict(by_leaf)
    assert list(by_path) == list(EVERY)                               # in the order asked


def test_TWO_batches_and_ZERO_gets_when_the_batch_serves_everything(book, monkeypatch):
    kl, root, leaves, content = book
    backend = _count(monkeypatch, kl)
    got = kl.read_shallow_many(leaves, root=root)
    assert dict(got) == EVERY
    assert len(backend.batches) == 2, backend.batches
    assert sorted(backend.batches[0]) == sorted(leaves.values())
    # the second batch is ONLY the content that lives elsewhere: a staged leaf is its own content, held
    assert sorted(backend.batches[1]) == sorted(content[p] for p in POINTERS)
    assert backend.reads == [], f"per-object gets although the batch served everything: {backend.reads}"


def test_ONE_batch_when_no_leaf_points_elsewhere(book, monkeypatch):
    kl, root, leaves, _content = book
    backend = _count(monkeypatch, kl)
    got = kl.read_shallow_many({p: leaves[p] for p in STAGED}, root=root)
    assert dict(got) == STAGED
    assert len(backend.batches) == 1 and backend.reads == []


def test_WITHOUT_a_batch_route_each_object_is_read_EXACTLY_once(book, monkeypatch):
    kl, root, leaves, content = book
    backend = _count(monkeypatch, kl, batch=False)
    assert dict(kl.read_shallow_many(leaves, root=root)) == EVERY
    per = Counter(backend.reads)
    wanted = set(leaves.values()) | set(content.values())
    assert set(per) == wanted, (set(per) ^ wanted)                    # none missing, none extra
    assert set(per.values()) == {1}, per                              # and none twice
    assert backend.batches == []


def test_a_kuri_the_batch_OMITTED_is_read_once_and_NEVER_re_asked(book, monkeypatch):
    kl, root, leaves, content = book
    backend = _count(monkeypatch, kl)
    omit = leaves["/docs/a.txt"]
    real = backend._read_batch

    def partial(kuris):
        out = real(kuris)
        out.pop(omit, None)
        return out

    monkeypatch.setattr(backend, "_read_batch", partial)
    assert dict(kl.read_shallow_many(leaves, root=root)) == EVERY
    assert backend.reads == [omit]
    assert all(omit not in b for b in backend.batches[1:]), backend.batches


def test_a_TAMPERED_batch_frame_is_never_accepted(book, monkeypatch):
    """The batch swaps one pointer leaf for ANOTHER real leaf's bytes (a valid object — only its address
    is wrong) and garbles one content frame. The verifying store drops both; each is re-read with `get`,
    and every path still reads its own bytes."""
    kl, root, leaves, content = book
    a, c = leaves["/docs/a.txt"], leaves["/docs/c.txt"]
    swapped = kl._proxy_store().get(c)
    backend = _count(monkeypatch, kl, tamper={a: swapped, content["/notes/n.txt"]: b"garbled"})
    assert dict(kl.read_shallow_many(leaves, root=root)) == EVERY
    assert sorted(backend.reads) == sorted([a, content["/notes/n.txt"]])


def test_a_WRONG_KEY_is_the_same_loud_DecryptionError(book, monkeypatch):
    kl, root, leaves, _content = book
    monkeypatch.setattr(kl, "key", generate_key())
    got = kl.read_shallow_many(leaves, root=root)
    for p in EVERY:
        with pytest.raises(DecryptionError, match="cannot unseal"):
            got[p]
        with pytest.raises(DecryptionError):
            kl.read_shallow(p, root=root)
    with pytest.raises(DecryptionError):
        dict(got)


def test_a_CROSS_BOOK_shortcut_is_NotInTree_for_THAT_path_only(book):
    kl, root, leaves, content = book
    store = kl._proxy_store()
    shortcut = store.put(canonical_json({"ytype": "/ytypes/document/", "name": "Document leaf",
                                         "source": {"ypath": ypath_for("ANOTHERBOOK",
                                                                       content["/docs/a.txt"])}}).encode())
    got = kl.read_shallow_many(dict(leaves, **{"/docs/x.txt": shortcut}), root=root)
    with pytest.raises(NotInTree, match="cross-book shortcut"):
        got["/docs/x.txt"]
    assert isinstance(got.error("/docs/x.txt"), NotInTree) and "/docs/x.txt" in got
    assert {p: got[p] for p in EVERY} == EVERY                        # the others still read


def test_a_MISSING_path_raises_what_read_shallow_raises_and_the_others_read(book):
    kl, root, _leaves, _content = book
    with pytest.raises(NotInTree) as direct:
        kl.read_shallow("/docs/nope.txt", root=root)
    got = kl.read_shallow_many(["/docs/a.txt", "/docs/nope.txt", "/nothere/z.txt"], root=root)
    with pytest.raises(NotInTree) as many:
        got["/docs/nope.txt"]
    assert str(many.value) == str(direct.value)
    with pytest.raises(NotInTree):
        got["/nothere/z.txt"]
    assert got["/docs/a.txt"] == b"alpha" and got.error("/docs/a.txt") is None
    with pytest.raises(NotInTree):
        dict(got)                                                     # strict: the first failure, in order
    with pytest.raises(KeyError):
        got["/never/asked"]


def test_a_falsy_leaf_kuri_resolves_THAT_path(book, monkeypatch):
    kl, root, leaves, _content = book
    backend = _count(monkeypatch, kl)
    got = kl.read_shallow_many(dict(leaves, **{"/docs/a.txt": ""}), root=root)
    assert dict(got) == EVERY
    assert backend.reads, "the one unresolved path walks its folders"


def test_the_live_root_is_read_ONCE_and_not_at_all_for_leaves_or_a_pin(book, monkeypatch):
    kl, root, leaves, _content = book
    calls = []
    real = kl._origin_root
    monkeypatch.setattr(kl, "_origin_root", lambda: calls.append(1) or real())
    assert dict(kl.read_shallow_many(list(EVERY))) == EVERY and len(calls) == 1
    kl.read_shallow_many(list(EVERY), root=root)
    kl.read_shallow_many(leaves)
    assert len(calls) == 1


def test_read_shallow_is_the_core_with_batching_OFF(book, monkeypatch):
    """Its cost is unchanged: no batch call, and a staged leaf (its own content) is read ONCE — the
    unseal uses the bytes the source-bearing check read."""
    kl, root, leaves, content = book
    backend = _count(monkeypatch, kl)
    assert kl.read_shallow("/docs/b.txt", root=root) == b"beta"
    assert backend.batches == []
    assert Counter(backend.reads)[leaves["/docs/b.txt"]] == 1
    backend.reads.clear()
    assert kl.read_shallow("/docs/a.txt", root=root) == b"alpha"
    per = Counter(backend.reads)
    assert per[leaves["/docs/a.txt"]] == 1 and per[content["/docs/a.txt"]] == 1


def test_an_unborn_book_reads_nothing_at_any_path(tmp_path):
    chain = MetariumFake()
    chain.actants[CID], chain.arikuris[CID], chain.locked_by[CID] = {"op"}, set(), None
    origin = _stack(chain, tmp_path, "origin")
    from content.store import CachingProxyBackend, LocalDirBackend
    factory = lambda bu: CachingProxyBackend(                              # noqa: E731
        LocalDirBackend(str(tmp_path / "cache" / bu)), origin.book_store(bu).backend)
    kl = KilaiLocal.clone(origin_book_uuid="BK", origin_channel_id=CID, origin_stack=origin,
                          local_stack=_stack(chain, tmp_path, "local", factory), key=KEY,
                          project_path=str(tmp_path / "p.json"), signer="op", shallow=True)
    got = kl.read_shallow_many(["/a", "/b"])
    for p in ("/a", "/b"):
        with pytest.raises(NotInTree, match="nothing anchored"):
            got[p]
    with pytest.raises(NotInTree, match="nothing anchored"):
        kl.read_shallow("/a")


def test_one_path_as_a_string_is_refused():
    with pytest.raises(TypeError, match="read_shallow"):
        KilaiLocal._read_leaves(None, "/docs/a.txt", root=None, batch=True)


def test_a_STORE_with_no_read_batch_at_all_reads_per_object_once(book, monkeypatch):
    """A duck-typed book store (a caller's wrapper, a test double) that has no `read_batch` attribute is a
    store with no batch route — the per-object path, each object once — never an AttributeError."""
    kl, root, leaves, content = book
    real = kl._proxy_store()
    gets = []

    class Bare:
        def get(self, kuri):
            gets.append(kuri)
            return real.get(kuri)

    monkeypatch.setattr(kl, "_proxy_store", lambda: Bare())
    assert dict(kl.read_shallow_many(leaves, root=root)) == EVERY
    assert sorted(gets) == sorted(set(leaves.values()) | set(content.values()))


def test_get_RAISES_a_stored_failure_even_when_it_is_a_KeyError(book):
    """`Mapping.get` catches `KeyError`, and a stored failure can be one: `navigate.children` raises it for
    a folder item with no `yobj_name`/`ytype`. The inherited `get` would hand back the default for a read
    that FAILED; only a path that was never asked may answer the default."""
    kl, root, _leaves, _content = book
    store = kl._proxy_store()
    bad_root = store.put(canonical_json({"ytype": navigate.LIST_YTYPE,
                                         "items": [{"yobj_label": "/x.txt"}]}).encode())
    with pytest.raises(KeyError):
        kl.read_shallow("/x.txt", root=bad_root)                      # what read_shallow raises for it
    got = kl.read_shallow_many(["/x.txt"], root=bad_root)
    assert isinstance(got.error("/x.txt"), KeyError)
    with pytest.raises(KeyError):
        got.get("/x.txt")
    with pytest.raises(KeyError):
        got.get("/x.txt", b"a default")
    assert got.get("/never/asked") is None and got.get("/never/asked", b"d") == b"d"
    ok = kl.read_shallow_many(["/docs/a.txt"], root=root)
    assert ok.get("/docs/a.txt") == b"alpha" == ok.get("/docs/a.txt", b"d")


def test_get_on_a_hand_built_mapping_raises_every_stored_failure():
    got = ShallowReads(["/a", "/b", "/c"], {"/a": b"A"},
                       {"/b": KeyError("ytype"), "/c": NotInTree("no 'c'")})
    assert got.get("/a") == b"A"
    with pytest.raises(KeyError):
        got.get("/b", b"default")
    with pytest.raises(NotInTree):
        got.get("/c")
    assert got.get("/z", b"default") == b"default"
